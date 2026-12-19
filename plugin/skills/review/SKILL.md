---
name: review
description: >-
  Reviews database migrations before they run: what destroys data (dropped tables and columns,
  TRUNCATE, DELETE or UPDATE without WHERE), what locks or rewrites a busy table (indexes built
  without CONCURRENTLY, NOT NULL and foreign keys validated under lock, column type changes,
  volatile defaults), what fails on a table that already has rows, and what breaks running code
  (renames). Ranks findings by severity with the safe pattern for each. Covers plain SQL
  (Flyway, golang-migrate, goose, dbmate, Prisma, Liquibase SQL), Alembic, Django and Rails. Use
  when the user writes or shares a migration, asks whether a migration is safe for production,
  or asks to run migrations (review first). Not for query tuning, ORM model design, or
  migrations that have already run.
argument-hint: "[migration-file ... | project-dir]"
allowed-tools: Read Glob Grep
---

# Review database migrations

Produce a verdict-first risk review of the migrations that are about to run. The review is
read-only: never run the migrations, never connect to a database without asking, and never edit
a migration unless the user asks for the fix.

When the user asks to run migrations, review the pending ones first. If the verdict is BLOCK,
show the critical findings and run nothing until the user has read them and says, in their own
words, that they accept the data loss. A general "run the migrations" given before the findings
were shown does not count.

## 1. Find the pending migrations

| Situation | What to do |
|---|---|
| The user names files | Review those. |
| A git repository | Migration files added or changed on this branch: `git status --porcelain` and `git diff --name-only` against the merge base with the default branch, limited to the migration directories. |
| The user wants to know what the database still needs | The tool's status command (`alembic current` and `alembic heads`, `manage.py showmigrations --plan`, `rails db:migrate:status`, `prisma migrate status`, `flyway info`). These connect to the database: ask first. |
| Nothing else works | Review every migration file, and say that already-applied ones are included. |

Common locations: `db/migrate/*.rb` (Rails), `*/migrations/0*.py` (Django), `alembic/versions/`
or `migrations/versions/` (Alembic), `prisma/migrations/*/migration.sql`, `db/migration/V*__*.sql`
(Flyway), `migrations/*.sql` and `db/migrations/*.sql` (golang-migrate, goose, dbmate).

For Django `AlterField` and Alembic `alter_column`, the exact SQL tells more:
`python manage.py sqlmigrate <app> <migration>` or `alembic upgrade <from>:<to> --sql` (offline, no
database needed). Review that SQL too.

## 2. Review each statement

Read each pending file. Review only the up direction: skip `def downgrade`, `def down`,
`-- +goose Down`, `-- migrate:down`, `*.down.sql` and Flyway `U__` files. Ignore text inside
comments and string literals (including PostgreSQL `$$` bodies).

For every statement or framework call, apply the rules in
[references/rules.md](references/rules.md), noting:

- the target database (PostgreSQL unless the files show MySQL: backticks, `ENGINE=`,
  `MODIFY COLUMN`; or SQLite);
- whether the file runs inside a transaction (see the transaction table in the rules);
- tables created earlier in the same migration: they are empty, so lock and rewrite rules do
  not apply to them;
- whether the file sets `lock_timeout` before taking heavy locks.

## 3. Write the review

Start with one line: the verdict, how many files, and the worst finding.

- **BLOCK** if any finding is CRITICAL, **WARN** if any is HIGH, **REVIEW** if any is MEDIUM,
  otherwise **OK**. OK means the rules found nothing; it does not prove the migration is correct.

Then:

1. **What breaks**: each CRITICAL and HIGH finding, most serious first: file and line, what
   happens in production (rows lost, writes blocked for the length of a table scan, the
   migration failing halfway, running application instances erroring after a rename), and the
   safe pattern.
2. **Worth checking**: MEDIUM findings in one short list.
3. **Before running**: table sizes to check, whether to split the migration, and the
   `lock_timeout` setting, as far as the findings call for them.

The rules do not know table sizes: a HIGH finding on a table with ten rows is harmless, so ask
about size when it decides the answer.
