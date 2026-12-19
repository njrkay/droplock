# Migration rules

Severities: **CRITICAL** destroys data. **HIGH** takes a long lock, rewrites a table, fails on a
table that has rows, or breaks application code that is still running. **MEDIUM** deserves a
look. **LOW** is a note.

Lock and rewrite rules are written for PostgreSQL. They do not apply to tables created earlier
in the same migration.

## Data loss (CRITICAL)

| Statement | Safe pattern |
|---|---|
| `DROP TABLE` | rename the table first and drop it in a later release once nothing reads it; back it up |
| `DROP SCHEMA`, `DROP DATABASE` | a decision for the user, with a backup |
| `TRUNCATE` | a decision for the user |
| `DELETE FROM t` without `WHERE` | add a `WHERE`; if emptying the table is the intent, say so and back it up |
| `ALTER TABLE ... DROP COLUMN` (or `DROP` of a column) | stop using the column in code, deploy, then drop it in a later migration |
| Alembic `op.drop_table`, `op.drop_column` | as above |
| Django `DeleteModel`, `RemoveField` | remove the field from code first (keep the column), deploy, then drop it later |
| Rails `drop_table`, `remove_column`, `remove_columns`, `remove_reference`, `remove_timestamps`, `t.remove` | add the columns to `self.ignored_columns` and deploy first, then remove them |

## Locks, rewrites and failures (HIGH)

| Statement | Why | Safe pattern |
|---|---|---|
| `CREATE INDEX` without `CONCURRENTLY` | blocks every write until the index is built | `CREATE INDEX CONCURRENTLY`, in a migration not wrapped in a transaction |
| `CREATE INDEX CONCURRENTLY` or `DROP INDEX CONCURRENTLY` inside a transaction | the migration fails | run it outside a transaction (see the transaction table) |
| `ADD COLUMN ... NOT NULL` without `DEFAULT` | fails on any table with rows | add it nullable or with a constant default, backfill, then add `NOT NULL` |
| `ADD COLUMN ... DEFAULT now()` (or `random()`, `gen_random_uuid()`, `uuid_generate_v4()`, `nextval`, `clock_timestamp()`) | rewrites every row under an exclusive lock | add without a default, backfill in batches, then set the default |
| `ADD COLUMN` of `serial`/`bigserial`, `GENERATED ... AS IDENTITY`, or `GENERATED ALWAYS AS (...) STORED` | rewrites the table | add a plain nullable column, backfill, then add the default |
| `ALTER COLUMN ... TYPE` (MySQL: `MODIFY`, `CHANGE COLUMN`) | rewrites the table and blocks reads and writes; non-convertible values make it fail | add a new column, backfill in batches, switch code, drop the old one (changing to `text` or unbounded `varchar` is usually metadata-only: LOW) |
| `ALTER COLUMN ... SET NOT NULL` | scans every row under an ACCESS EXCLUSIVE lock | `ADD CONSTRAINT ... CHECK (col IS NOT NULL) NOT VALID`, `VALIDATE CONSTRAINT` separately, then `SET NOT NULL` (PostgreSQL 12+ skips the scan) |
| `ADD CONSTRAINT ... FOREIGN KEY` or `CHECK` without `NOT VALID` | validates every row while blocking writes (on both tables for a foreign key) | add with `NOT VALID`, then `VALIDATE CONSTRAINT` in a separate migration |
| `ADD CONSTRAINT ... UNIQUE` or `PRIMARY KEY` without `USING INDEX`, or a `UNIQUE` column | builds an index while blocking reads and writes; fails on duplicates | `CREATE UNIQUE INDEX CONCURRENTLY`, then `ADD CONSTRAINT ... USING INDEX` |
| `UPDATE t SET ...` without `WHERE` | rewrites every row in one transaction, locking them all; old values are lost | backfill in batches outside the schema migration |
| `REINDEX` without `CONCURRENTLY` | blocks writes | `REINDEX CONCURRENTLY` (PostgreSQL 12+) |
| `VACUUM FULL`, `CLUSTER`, `SET TABLESPACE`, `SET LOGGED`/`UNLOGGED`, MySQL `ENGINE=` | rewrites the table under an exclusive lock | `pg_repack`, or a maintenance window |
| `LOCK TABLE` | explicit lock for the rest of the transaction | avoid in migrations |

## Breaks running code (HIGH)

| Statement | Safe pattern |
|---|---|
| `RENAME COLUMN`, `RENAME TO`, `RENAME TABLE`, `ALTER TYPE ... RENAME VALUE` | add the new column, write to both, backfill, switch reads, then drop the old one; a view with the old name can bridge a table rename |
| Alembic `op.rename_table`, `op.alter_column(..., new_column_name=...)` | as above |
| Django `RenameField`, `RenameModel`, `AlterModelTable` | keep the database name with `db_column`/`db_table`, or add-copy-switch-drop across releases |
| Rails `rename_column`, `rename_table`, `t.rename` | as above |

## Framework calls

| Framework | Call | Severity and reason |
|---|---|---|
| Alembic | `op.add_column(..., nullable=False)` without `server_default` | HIGH: fails on rows |
| Alembic | `op.alter_column(..., type_=...)` | HIGH: rewrite |
| Alembic | `op.alter_column(..., nullable=False)` | HIGH: `SET NOT NULL` scan |
| Alembic | `op.create_index` without `postgresql_concurrently=True` | HIGH; with it, it must sit inside `with op.get_context().autocommit_block():` or it fails |
| Alembic | `op.create_foreign_key`, `op.create_check_constraint`, `op.create_unique_constraint`, `op.create_primary_key` | HIGH: validated or built under lock; use `op.execute` with `NOT VALID` / `USING INDEX` |
| Alembic | `op.drop_index` without `postgresql_concurrently=True` | MEDIUM |
| Alembic | `op.execute("...")` | review the SQL inside with the SQL rules |
| Alembic | `op.bulk_insert`, `op.get_bind()` data changes | MEDIUM: data migration in the schema transaction |
| Django | `AddField` without `null=True`, `default=` or `db_default=` on an existing model | HIGH: fails on rows |
| Django | `AddField` with `ForeignKey`/`OneToOneField` | HIGH: constraint and index under lock; use `db_constraint=False`, `db_index=False`, then add them safely |
| Django | `AddField(..., unique=True)` | HIGH: builds an index under lock |
| Django | `AddIndex`, `AlterIndexTogether` | HIGH: use `AddIndexConcurrently` (`django.contrib.postgres.operations`) with `atomic = False` |
| Django | `AddIndexConcurrently` without `atomic = False` | HIGH: fails |
| Django | `AddConstraint`, `AlterUniqueTogether` | HIGH: validated under lock |
| Django | `AlterField` | MEDIUM: check the SQL with `sqlmigrate` |
| Django | `RemoveIndex` | MEDIUM: use `RemoveIndexConcurrently` |
| Django | `RunPython` | MEDIUM: make it batch and give it a reverse function |
| Django | `RunSQL("...")` | review the SQL with the SQL rules |
| Rails | `add_column ..., null: false` without `default:` | HIGH: fails on rows |
| Rails | `add_column ..., default: -> { ... }` | HIGH: computed default rewrites the table |
| Rails | `change_column` | HIGH: rewrite |
| Rails | `change_column_null ..., false` | HIGH: use `add_check_constraint ... validate: false`, `validate_check_constraint`, then `change_column_null` |
| Rails | `add_index` without `algorithm: :concurrently` | HIGH; with it, the class needs `disable_ddl_transaction!` |
| Rails | `add_reference`/`add_belongs_to` | HIGH: builds an index (use `index: {algorithm: :concurrently}`), and with `foreign_key: true` validates under lock (use `validate: false`) |
| Rails | `add_foreign_key`, `add_check_constraint` without `validate: false` | HIGH |
| Rails | `remove_index` without `algorithm: :concurrently` | MEDIUM |
| Rails | `execute "..."` or `execute <<~SQL ... SQL` | review the SQL with the SQL rules |

## Medium and low

| Statement | Severity |
|---|---|
| `DELETE` or `UPDATE` with `WHERE` | MEDIUM: batch large changes, keep a copy |
| `DROP INDEX` without `CONCURRENTLY` | MEDIUM |
| `DROP CONSTRAINT`, `DROP FOREIGN KEY`, `DROP PRIMARY KEY`, `DROP CHECK` | MEDIUM: bad data can be written from now on |
| `DROP VIEW`, `FUNCTION`, `PROCEDURE`, `TRIGGER`, `SEQUENCE`, `TYPE` | MEDIUM: check dependents |
| `ADD COLUMN ... REFERENCES` | MEDIUM: locks the referenced table |
| A file with HIGH lock-taking statements and no `SET lock_timeout` | MEDIUM: a statement waiting for its lock blocks every query behind it; start with `SET lock_timeout = '5s'` and retry |
| `ADD COLUMN ... DEFAULT <constant>` | LOW: metadata-only on PostgreSQL 11+, a rewrite on older versions |
| `ALTER TYPE ... ADD VALUE` inside a transaction | LOW: not allowed before PostgreSQL 12 |
| MySQL `CREATE INDEX`/`ADD INDEX` without `ALGORITHM=INPLACE, LOCK=NONE` | LOW: usually online, but nothing guarantees it |

## Which files run inside a transaction

| Tool | Default | Way out |
|---|---|---|
| Plain SQL file | only between explicit `BEGIN` and `COMMIT` | — |
| Flyway (`V*__*.sql`) on PostgreSQL | each migration in a transaction | `executeInTransaction=false` in a `.conf` file beside the script |
| Prisma (`migration.sql`) on PostgreSQL | in a transaction | put the statement in its own migration |
| goose | in a transaction | `-- +goose NO TRANSACTION` |
| dbmate | in a transaction | `-- migrate:up transaction:false` |
| golang-migrate | no wrapping | — |
| Alembic on PostgreSQL | `upgrade()` in a transaction | `with op.get_context().autocommit_block():` |
| Django on PostgreSQL | each migration atomic | `atomic = False` on the `Migration` class |
| Rails | each migration in a transaction | `disable_ddl_transaction!` |
