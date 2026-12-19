# Changelog

## 0.1.1 — 2026-12-19

Rule corrections and fixes from a review of both editions.

Directory edition (`plugin/`):

- Rules: `DEFAULT now()`/`CURRENT_TIMESTAMP` is evaluated once and is metadata-only on
  PostgreSQL 11+ (was reported as a rewrite); lock levels named for each statement (a `CHECK`
  blocks reads too, a foreign key blocks writes on both tables, `VALIDATE` lets both continue);
  `SET NOT NULL` pattern now drops the helper check; type changes list the cases that do not
  rewrite; `ALTER TYPE ... ADD VALUE` used in the same transaction fails on every version.
- New: partitioned tables (`CREATE INDEX` on the parent, `ATTACH`/`DETACH PARTITION`), MySQL
  online DDL and its non-transactional DDL, SQLite `ALTER TABLE` limits and table rebuilds,
  Django `db_column` renames and callable defaults, Rails `change_table` indexes.
- Transaction table: Flyway runs a migration of only `CONCURRENTLY` statements outside a
  transaction and refuses a mixed one, and its transactional lock can stall
  `CREATE INDEX CONCURRENTLY`; Prisma and golang-migrate run a multi-statement file as one
  transaction; Liquibase `runInTransaction:false`; Alembic shares one transaction across a run.
- Skill: asks before any shell command and says when one loads project code or connects to a
  database; works from the files when there is no shell; on WARN asks before running, on BLOCK
  runs nothing until the user accepts the loss in their own words, and asks again if a
  migration changes; reviews `DO` blocks.

Full edition:

- Analyzer: no longer misses a `DROP COLUMN` split across lines, statements inside `DO` blocks, a
  statement after a backslash-escaped quote in MySQL, `CONCURRENTLY` in Django `RunSQL` and
  Rails `execute` inside the migration transaction, or Liquibase changesets; Flyway file names
  with `_` versions or no directory are recognised; fewer false alarms (`now()` defaults,
  many-to-many fields, temporary tables dropped in the same migration, MySQL `RENAME INDEX`,
  `CONCURRENTLY` alone in a Flyway or Prisma migration, `op.execute` inside `autocommit_block`).
  New findings for partitions, `REINDEX`/`VACUUM` in a transaction, varchar length changes and
  Django callable defaults.
- Gate: sees migrate commands in here-documents, here-strings and pipes into a shell, in
  `sh -c` after `docker`/`kubectl`, `env -S` and `python -m django`; gates `diesel setup` and
  `sqlx database setup`; leaves `rails db:setup`, `db:migrate:reset`, `db:migrate VERSION=`,
  `manage.py migrate <app> <migration>`, `migrate goto`, `atlas migrate down`,
  `liquibase update-testing-rollback` and `flyway -cleanOnValidationError=true` to the user.

## 0.1.0 — 2026-12-19

First release.

- `review` skill: verdict-first risk review of pending migrations, recorded for the gate.
- `approve` skill: user-only acceptance of a BLOCK verdict; `--revoke`.
- `analyze_migration.py`: data-loss, lock, rewrite, failure and rename rules for plain SQL
  (PostgreSQL, MySQL, SQLite), Alembic, Django and Rails, with each tool's transaction
  conventions; up direction only. Standard library only.
- Migrate gate hook (plain bash; runs nothing but a hash tool): lets migrate commands of 16 tools
  run only while every migration file is exactly as reviewed, and always leaves dropping,
  resetting and rolling back a database to the user.
- Option: `migrate_gate`.
