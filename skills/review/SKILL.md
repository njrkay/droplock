---
name: review
description: >-
  Reviews database migrations before they run, with a bundled deterministic analyzer: what
  destroys data (dropped tables and columns, TRUNCATE, DELETE or UPDATE without WHERE), what locks
  or rewrites a busy table (indexes built without CONCURRENTLY, NOT NULL and foreign keys
  validated under lock, column type changes, volatile defaults), and what breaks running code
  (renames). Ranks findings by severity with the safe pattern for each, and records the review
  so the Droplock gate lets the migrate command run. Covers plain SQL (Flyway, golang-migrate,
  goose, dbmate, Prisma, Liquibase SQL), Alembic, Django and Rails migrations. Use when the user
  writes or shares a migration, asks whether a migration is safe for production, or asks to run
  migrations (review first). Not for query tuning, ORM model design, or migrations that have
  already run.
argument-hint: "[migration-file ... | project-dir]"
allowed-tools: Read Glob Grep
---

# Review database migrations

Produce a verdict-first risk review of the migrations that are about to run, then record it.
The review is read-only: never run the migrations, never connect to a database without asking,
and never edit a migration unless the user asks for the fix to be made.

## 1. Find the project root and the pending migrations

The **project root** is the directory the migrate command runs in: the one holding
`alembic.ini`, `manage.py`, `Gemfile` with `db/migrate/`, `prisma/`, `flyway.conf`, or the
`migrations/` directory the tool is pointed at. In a monorepo, ask which service if it is unclear.

The **pending migrations** are the ones not yet applied to the target database:

| Situation | What to do |
|---|---|
| The user names files | Review those. |
| A git repository | Migration files added or changed on this branch: `git status --porcelain` and `git diff --name-only $(git merge-base HEAD origin/main) -- <migration dirs>` (use the default branch's name). These need a shell: ask the user before running them. |
| The user wants to know what the database still needs | The tool's status command (`alembic current` and `alembic heads`, `manage.py showmigrations --plan`, `rails db:migrate:status`, `prisma migrate status`, `flyway info`). These connect to the database: ask first. |
| Nothing else works | Review every migration file and say that already-applied ones are included. |

For Django `AlterField` and Alembic `alter_column` findings, the exact SQL tells more:
`python manage.py sqlmigrate <app> <migration>` or `alembic upgrade <from>:<to> --sql` (offline,
no database needed, but they load the project's settings or `env.py`: ask the user first, as for
the `git` commands). Save the output to a temporary `.sql` file and review that too.

## 2. Run the analyzer and record the review

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/analyze_migration.py <pending files or dirs> --record <project root>
```

- On Windows, if `python3` is not found, use `python` or `py -3`. Python 3.9 or later.
- `--record` writes `<project root>/.droplock/review` with the verdict and a SHA-256 of every
  migration file in the project (with its own `.gitignore`). The Droplock gate lets a migrate
  command run only while those files are unchanged, so record after the user's last edit.
  If the project keeps migrations somewhere unusual, add `--glob '<pattern>'` (relative to the
  root, `/` separators) for each location.
- `--dialect mysql` or `--dialect sqlite` when the target is not PostgreSQL and the files do not
  make it obvious (backticks, `ENGINE=`).
- In chat on claude.ai `${CLAUDE_SKILL_DIR}` is not substituted and there is no gate; run the
  script by its path relative to this file (`scripts/analyze_migration.py`) without `--record`.
- If Python is not available, review by hand with the rules in section 4 and say so; no review
  is recorded, so the gate stays closed.

## 3. Write the review

Start with one line: the verdict (BLOCK, WARN, REVIEW or OK), how many files, and the worst
finding. Then:

1. **What breaks**: each CRITICAL and HIGH finding, most serious first: the file and line, what
   happens in production (rows lost, writes blocked for the length of a table scan, the
   migration failing halfway, running pods erroring after a rename), and the safe pattern from
   the analyzer's fix.
2. **Worth checking**: MEDIUM findings in one short list.
3. **Before running**: table sizes to check, whether to split the migration, and the
   `lock_timeout` setting, only as far as the findings call for them.

If the verdict is **BLOCK**, say plainly that the gate will refuse the migrate command, and that
if the user still wants to run it they must type `/droplock:approve` themselves after reading
the critical findings. Never run the approval yourself.

OK means the rules found nothing; it does not prove the migration is correct, and the analyzer
does not know table sizes: a HIGH finding on a table with ten rows is harmless.

## 4. What the rules look for

- **Data loss (CRITICAL):** `DROP TABLE`, `DROP SCHEMA`, `TRUNCATE`, `DELETE` without `WHERE`,
  `DROP COLUMN` and the framework equivalents (`op.drop_column`, `RemoveField`,
  `remove_column`, `DeleteModel`, `drop_table`).
- **Locks, rewrites and failures (HIGH):** `CREATE INDEX` without `CONCURRENTLY` (or
  `CONCURRENTLY` inside a transaction, which fails), `ADD COLUMN ... NOT NULL` without a default,
  per-row defaults (`random()`, UUIDs; `now()` is evaluated once), serial or identity columns, column type changes,
  `SET NOT NULL`, foreign keys and checks without `NOT VALID`, unique or primary key constraints
  without `USING INDEX`, `UPDATE` without `WHERE`, `VACUUM FULL`, `CLUSTER`, `LOCK TABLE`.
- **Breaks running code (HIGH):** renamed tables, columns and enum values.
- **Medium:** filtered `DELETE`/`UPDATE`, data migrations, dropped indexes and constraints,
  Django `AlterField`, missing `lock_timeout` in a file that takes heavy locks.

Only the up direction is reviewed: `def downgrade`, `def down`, `-- +goose Down`,
`-- migrate:down`, `*.down.sql` and Flyway `U__` files are skipped.
