# Changelog

## 1.0.0 — 2026-12-19

First release, in two editions.

Directory edition (`plugin/`, Markdown skill only):

- `review` skill: verdict-first risk review of pending migrations (BLOCK, WARN, REVIEW, OK) with
  the safe pattern for each finding. Asks before any shell command and says when one connects
  to a database; on WARN asks before running; on BLOCK runs nothing until the user accepts the
  data loss in their own words, and asks again if a migration changes.
- Rule catalogue: data loss, locks (with the lock level of each statement), table rewrites,
  failures on non-empty tables and renames for PostgreSQL, plus MySQL online DDL and SQLite
  limits; partitioned tables; Alembic, Django and Rails calls; and each tool's transaction
  conventions (Flyway, Prisma, golang-migrate, goose, dbmate, Liquibase, Alembic, Django, Rails).

Full edition (repository root, local install):

- `analyze_migration.py`: standard-library analyzer for plain SQL, Alembic, Django and Rails
  migrations, up direction only, including `DO` blocks and `CONCURRENTLY` inside transactions.
- `approve` skill: user-only acceptance of a BLOCK verdict; `--revoke`.
- Migrate gate hook (plain bash; runs nothing but a hash tool): lets the migrate commands of 16
  tools run only while every migration file is exactly as reviewed, sees commands inside shells,
  here-documents, `docker`/`kubectl` exec and `python -m django`, and always leaves dropping,
  resetting and rolling back a database to the user.
- Option: `migrate_gate`.
- 124 analyzer tests and 98 gate scenarios, run in CI on Linux, macOS (bash 3.2) and Windows.
