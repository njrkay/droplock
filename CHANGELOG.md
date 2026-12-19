# Changelog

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
