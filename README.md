# Droplock

**Risk review for database migrations, before they run.**

A migration that drops a column, builds an index without `CONCURRENTLY` on a busy table, or adds
a `NOT NULL` column without a default looks harmless in a pull request and takes production down
when it runs. Droplock reads the migrations that are about to run and tells you what destroys
data, what locks or rewrites a table, what fails on a table that already has rows, and what
breaks the application code that is still running. Every finding is ranked and comes with the
safe pattern. In Claude Code and Cowork, a gate refuses migrate commands until the exact
migration files have been reviewed.

> PostgreSQL, MySQL and the migration tools named here are trademarks of their respective
> owners. This is an independent project, not affiliated with any of them or with Anthropic.

**Try it without Claude:**

```bash
python3 skills/review/scripts/analyze_migration.py db/migrations/
```


## Two editions

This repository holds two editions of the plugin:

- **`plugin/`, the Claude directory edition.** Markdown skills only, with no hooks and no scripts,
  as the directory requires of publishers that are not Verified organizations. Install it from
  **Customize → Plugins** in Claude. See [plugin/README.md](plugin/README.md).
- **The repository root, the full edition** described below, with the bundled code. Install it
  locally with `claude --plugin-dir ./droplock`.

## What it does

| Component | Where it runs | What it does |
|---|---|---|
| `/droplock:review [files \| project-dir]` (skill) | chat, Cowork, Claude Code | Finds the pending migrations, runs the analyzer, writes a verdict-first review with the safe pattern for each finding, and records the review so the gate opens. Also triggers on its own when you share a migration or ask to run migrations. |
| `/droplock:approve [project-dir]` (skill) | Cowork, Claude Code | Records your explicit decision to run migrations whose verdict was **BLOCK**. User-invoked only (`disable-model-invocation`): Claude cannot start it, and it makes Claude restate the data loss and wait for your words. `--revoke` closes the gate again. |
| Migrate gate (hook, `hooks/droplock-gate.sh`) | Cowork, Claude Code | A `PreToolUse` hook on the Bash tool. Lets `alembic upgrade`, `manage.py migrate`, `rails db:migrate`, `prisma migrate deploy`/`dev`, `flyway migrate`, `liquibase update`, `migrate up`, `goose up`, `dbmate up`, `knex migrate:latest`, `sequelize db:migrate`, `typeorm migration:run`, `drizzle-kit migrate`, `diesel migration run`, `sqlx migrate run` and `atlas migrate apply` run only while every migration file in the project is exactly as reviewed (and, after BLOCK, approved). Always leaves dropping, resetting, cleaning or rolling back a database to you (`rails db:drop`/`db:reset`/`db:setup`/`db:rollback`, `rails db:migrate VERSION=`, `prisma migrate reset`, `manage.py flush`, `manage.py migrate <app> zero` or `<app> <migration>`, `alembic downgrade`, `flyway clean` and `-cleanOnValidationError=true`, `migrate drop`/`down`/`goto`, and the equivalents for the other tools). Plain bash that runs nothing but a hash tool on the migration files. |
| `skills/review/scripts/analyze_migration.py` | anywhere Python 3.9+ runs | The rule engine. Standard library only, no database connection, no network. Usable on its own and in CI (`--exit-code`). |

Verdicts: **BLOCK** (any critical finding), **WARN** (any high), **REVIEW** (any medium), **OK**.
OK means the rules found nothing; it does not mean the migration is correct.

### What the analyzer looks for

- **Data loss (CRITICAL):** `DROP TABLE`/`SCHEMA`/`DATABASE`, `TRUNCATE`, `DELETE` without
  `WHERE`, dropped columns, and the same in Alembic (`op.drop_table`, `op.drop_column`), Django
  (`DeleteModel`, `RemoveField`) and Rails (`drop_table`, `remove_column`, `t.remove`).
- **Locks and rewrites (HIGH, PostgreSQL):** `CREATE INDEX` without `CONCURRENTLY`, `CONCURRENTLY`
  inside a transaction (the migration fails), per-row defaults (`gen_random_uuid()`, `random()`,
  `clock_timestamp()`; `now()` is evaluated once and only noted), serial, identity and stored
  generated columns, column type changes, `SET NOT NULL`, foreign keys and checks without
  `NOT VALID`, unique and primary key constraints without `USING INDEX`, `UPDATE` without
  `WHERE`, `REINDEX`, `VACUUM FULL`, `CLUSTER`, `LOCK TABLE`, tablespace and logged/unlogged
  switches. Statements inside a `DO` block are reviewed too.
- **Fails on a table with rows (HIGH):** `ADD COLUMN ... NOT NULL` without a default.
- **Breaks running code (HIGH):** renamed tables, columns and enum values.
- **Medium:** filtered deletes and updates, data migrations (`RunPython`, `op.bulk_insert`),
  Django callable defaults (one value for every existing row), dropped indexes and constraints,
  `ATTACH`/`DETACH PARTITION`, Django `AlterField`, and a missing `lock_timeout` in a file that
  takes heavy locks.
- **MySQL** gets its own reading: backslash escapes in strings, `MODIFY`/`CHANGE COLUMN` copy the
  table, `DROP PARTITION` loses data, a `NOT NULL` column gets the implicit default; online index
  builds are noted when `ALGORITHM=INPLACE, LOCK=NONE` is not pinned.

Statements on a table created earlier in the same migration are not flagged (the table is
empty). Only the up direction is reviewed. Transaction wrapping is read from each tool's
conventions: explicit `BEGIN`, goose `NO TRANSACTION`, dbmate `transaction:false`, Liquibase
`runInTransaction:false`, Flyway (a migration made only of `CONCURRENTLY` statements runs outside
a transaction, a mixed one is refused), Prisma and golang-migrate (a file with several statements
runs as one transaction on PostgreSQL), Alembic `autocommit_block`, Django `atomic = False`, Rails
`disable_ddl_transaction!`.

## Install

From the directory in Claude: **Customize → Plugins**, search for *Droplock*. For development,
from a checkout: `claude --plugin-dir ./droplock`.

Requirements: Python 3.9 or later where the review runs (Claude's chat sandbox has it; on
Windows the skills use `python` or `py -3` when `python3` is not present). The gate needs
Claude Code or Cowork and a `bash` (Git Bash on Windows); it has no effect in chat.

## Use it

1. "Is this migration safe to run on production?" with the file attached or open.
2. "Review the pending migrations, then run them."
3. "Why would this Alembic migration lock the orders table, and how do I avoid it?"
4. "Run rails db:migrate." The gate asks for a review first.

**Standalone / CI**

```bash
python3 skills/review/scripts/analyze_migration.py db/migrate/ --exit-code      # exit 2 on BLOCK, 1 on WARN, 3 on unreadable input
python3 skills/review/scripts/analyze_migration.py prisma/migrations --format json
```

## How the gate works, and its limits

The gate is a speed bump that makes the safe workflow the convenient one, not a security boundary.

- `/droplock:review` writes `.droplock/review` in the project root: the verdict, the migration
  file patterns, and the SHA-256 of every file they match. The gate finds the record by walking
  up from the command's directory (following `cd`, and the directory of a `manage.py`,
  `alembic.ini`, `schema.prisma` or Flyway config named in the command), expands the same
  patterns, and compares names and hashes. Any added, removed, renamed or edited migration
  file closes the gate until the next review. `.droplock/` carries its own `.gitignore`.
- It sees only the command string. It looks through `cd`, `sudo`, `env`, `bundle exec`, `poetry
  run` and similar wrappers, `bash -c` strings (also after `docker compose exec` or `kubectl
  exec`), here-documents and pipes into a shell, and `&&`/`;`/`|` chains, but cannot see inside a
  script file, a Makefile target, a package.json script (`npm run migrate`) or an alias.
- It does not know which migrations the database has already applied; it checks that the files
  on disk are the ones reviewed.
- Claude can write the record file directly; the hook does not verify who wrote it.
- Windows: the hook needs Git Bash. Without a `bash`, Claude Code cannot start the hook and
  treats that as non-blocking. Commands run through the PowerShell tool are not gated.
- Turn it off with the plugin's **migrate_gate** option (`/plugin configure droplock@…` in
  Claude Code).

## What the plugin reads, runs, writes, and sends

- **Reads:** the migration files you point it at and, for the gate, the review record and the
  migration files it lists.
- **Runs:** the bundled Python scripts, and the bash hook, which runs nothing but `sha256sum`
  (or `shasum`) on the migration files. The review skill may suggest read-only tool commands
  (`git diff`, `manage.py sqlmigrate`, `alembic upgrade --sql`) and asks before any that connect
  to a database. Nothing is installed; there are no dependencies and no compiled code.
  `.github/` and `tests/` are development files that the plugin never runs.
- **Writes:** `.droplock/review` and `.droplock/.gitignore` in the project root. The record holds
  file names, hashes, the verdict, finding counts, a timestamp and, for an approval, the reason
  you gave; no migration contents.
- **Sends:** nothing. No database connections, no network requests, no telemetry.

See [PRIVACY.md](PRIVACY.md).

## Test it

```bash
python3 tests/test_analyzer.py       # SQL, Alembic, Django and Rails rules, record file, command line
bash tests/test_hook.sh              # gate scenarios: unreviewed, reviewed, changed, BLOCK and approval, destructive commands
python3 tests/check_submission.py    # the directory's pre-submission rules
claude plugin validate .
```

CI runs the analyzer on Python 3.9 and 3.13 and the gate on Ubuntu, macOS (with the system bash
3.2) and Windows (Git Bash).

## Security and contact

Report a destructive migration it misses, a gate bypass, or a false alarm at
https://github.com/njrkay/droplock/issues.

## License

MIT, see [LICENSE](LICENSE).
