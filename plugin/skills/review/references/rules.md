# Migration rules

Severities: **CRITICAL** destroys data. **HIGH** takes a long lock, rewrites a table, fails on a
table that has rows, or breaks application code that is still running. **MEDIUM** deserves a
look. **LOW** is a note.

The main tables are written for PostgreSQL; MySQL and SQLite have their own sections below. Lock
and rewrite rules do not apply to tables created earlier in the same migration (they are empty).

PostgreSQL locks named below:

- **ACCESS EXCLUSIVE** blocks reads and writes. Most `ALTER TABLE` forms take it.
- **SHARE** blocks writes; reads continue (`CREATE INDEX`).
- **SHARE ROW EXCLUSIVE** blocks writes (`ADD FOREIGN KEY`, on both tables; `CREATE TRIGGER`).
- **SHARE UPDATE EXCLUSIVE** lets reads and writes continue and blocks other schema changes
  (`VALIDATE CONSTRAINT`, `CREATE INDEX CONCURRENTLY`, `ATTACH PARTITION` on the parent).

Even a lock held for a moment first waits for every open transaction on the table, and every
query that arrives meanwhile queues behind it. That is why `lock_timeout` matters.

## Data loss (CRITICAL)

| Statement | Safe pattern |
|---|---|
| `DROP TABLE` (not a table created earlier in the same migration, such as a temporary one) | rename the table first and drop it in a later release once nothing reads it; back it up |
| `DROP SCHEMA`, `DROP DATABASE` | a decision for the user, with a backup |
| `TRUNCATE` | a decision for the user |
| `DELETE FROM t` without `WHERE` | add a `WHERE`; if emptying the table is the intent, say so and back it up |
| `ALTER TABLE ... DROP COLUMN` (or `DROP` of a column) | stop using the column in code, deploy, then drop it in a later migration |
| `DROP TABLE` of a partition; MySQL `DROP PARTITION`, `TRUNCATE PARTITION` | detach (PostgreSQL) or exchange (MySQL) the partition first and keep it until the data is confirmed unneeded |
| Alembic `op.drop_table`, `op.drop_column` | as above |
| Django `DeleteModel`, `RemoveField` (on a many-to-many field it drops the join table) | remove the field from code first (keep the column), deploy, then drop it later |
| Rails `drop_table`, `remove_column`, `remove_columns`, `remove_reference`, `remove_timestamps`, `t.remove` | add the columns to `self.ignored_columns` and deploy first, then remove them |

## Locks, rewrites and failures (HIGH)

| Statement | Why | Safe pattern |
|---|---|---|
| `CREATE INDEX` without `CONCURRENTLY` | SHARE lock: blocks every write until the index is built | `CREATE INDEX CONCURRENTLY`, in a migration not wrapped in a transaction |
| `CREATE INDEX CONCURRENTLY`, `DROP INDEX CONCURRENTLY`, `REINDEX ... CONCURRENTLY`, `DETACH PARTITION ... CONCURRENTLY` or `VACUUM` inside a transaction | the migration fails | run it outside a transaction (see the transaction table) |
| `ADD COLUMN ... NOT NULL` without `DEFAULT` | fails on any table with rows | add it nullable or with a constant default, backfill, then add `NOT NULL` |
| `ADD COLUMN ... DEFAULT` with a volatile function: `random()`, `gen_random_uuid()`, `uuid_generate_v4()`, `uuidv7()`, `clock_timestamp()`, `nextval(...)` | computed per row, so it rewrites every row under ACCESS EXCLUSIVE | add the column without a default, set the default in a second statement (it applies to new rows only), backfill in batches. `now()` and `CURRENT_TIMESTAMP` are not volatile: see LOW |
| `ADD COLUMN` of `serial`/`bigserial` or `GENERATED ... AS IDENTITY` | fills every row: rewrites the table under ACCESS EXCLUSIVE | add a nullable `bigint`, backfill in batches, then attach the sequence as its default |
| `ADD COLUMN ... GENERATED ALWAYS AS (...) STORED` | computes every row: rewrites the table under ACCESS EXCLUSIVE | a plain column kept current by the application or a trigger, backfilled in batches; or accept the rewrite on a small table. A virtual generated column (PostgreSQL 18, the default there) does not rewrite |
| `ALTER COLUMN ... TYPE` | rewrites the table and rebuilds its indexes under ACCESS EXCLUSIVE; values that do not convert make it fail | add a new column, backfill in batches, switch code, drop the old one. No rewrite (LOW): `varchar(n)` to a longer `varchar`, to unbounded `varchar` or to `text`; `numeric(p,s)` to a larger `p` with the same `s`. Shortening a `varchar`, `int` to `bigint`, and changes from other types do rewrite |
| `ALTER COLUMN ... SET NOT NULL` | scans every row under ACCESS EXCLUSIVE | `ADD CONSTRAINT c CHECK (col IS NOT NULL) NOT VALID`, then `VALIDATE CONSTRAINT c` in a separate transaction, then `SET NOT NULL` (PostgreSQL 12+ uses the validated check and skips the scan), then drop the check |
| `ADD CONSTRAINT ... FOREIGN KEY` without `NOT VALID` | checks every row while holding SHARE ROW EXCLUSIVE on both tables: writes to both are blocked | add it `NOT VALID`, then `VALIDATE CONSTRAINT` in a separate transaction (SHARE UPDATE EXCLUSIVE: reads and writes continue) |
| `ADD CONSTRAINT ... CHECK` without `NOT VALID` | checks every row under ACCESS EXCLUSIVE: reads and writes are blocked | as above |
| `ADD CONSTRAINT ... UNIQUE` or `PRIMARY KEY` without `USING INDEX`, or a `UNIQUE`/`PRIMARY KEY` column added to an existing table | builds an index under ACCESS EXCLUSIVE; fails on duplicates | `CREATE UNIQUE INDEX CONCURRENTLY`, then `ADD CONSTRAINT ... UNIQUE USING INDEX` (or `PRIMARY KEY USING INDEX`; make the columns `NOT NULL` first with the pattern above, or it scans for nulls) |
| `UPDATE t SET ...` without `WHERE` | rewrites every row in one transaction, locking them all; old values are lost | backfill in batches outside the schema migration |
| `REINDEX` without `CONCURRENTLY` | blocks writes, and reads that use the index | `REINDEX CONCURRENTLY` (PostgreSQL 12+), outside a transaction |
| `VACUUM FULL`, `CLUSTER`, `SET TABLESPACE`, `SET LOGGED`/`UNLOGGED` | rewrites the table under ACCESS EXCLUSIVE | `pg_repack`, or a maintenance window |
| `LOCK TABLE` | explicit lock for the rest of the transaction | avoid in migrations |
| `ALTER TYPE ... ADD VALUE`, then the new value used in the same transaction | fails: a new enum value cannot be used until it is committed (before PostgreSQL 12, `ADD VALUE` cannot run in a transaction at all) | add the value in its own migration, use it in a later one |

## Partitioned tables (PostgreSQL)

| Statement | Severity and why | Safe pattern |
|---|---|---|
| `CREATE INDEX` on a partitioned table | HIGH: `CONCURRENTLY` is not supported on the parent, so the build blocks writes to every partition | `CREATE INDEX ... ON ONLY parent` (instant; the index starts invalid), `CREATE INDEX CONCURRENTLY` on each partition, then `ALTER INDEX parent_idx ATTACH PARTITION partition_idx` for each; the parent index becomes valid once all are attached |
| `ALTER TABLE parent ...` (`SET NOT NULL`, `ADD CONSTRAINT`, `ALTER COLUMN TYPE`) | the scan or rewrite runs on every partition while the lock is held | apply the safe patterns above partition by partition where PostgreSQL allows it |
| `ATTACH PARTITION` | MEDIUM: ACCESS EXCLUSIVE on the table being attached, which is scanned to check the bound (the parent takes only SHARE UPDATE EXCLUSIVE on PostgreSQL 12+); a default partition is scanned too, under ACCESS EXCLUSIVE | add a `CHECK` matching the bound to the table (`NOT VALID`, then `VALIDATE`) before attaching, so the attach skips the scan; drop the check after. Give the default partition a check that excludes the new range |
| `DETACH PARTITION` | MEDIUM: ACCESS EXCLUSIVE on the parent; the rows leave queries on the parent | `DETACH PARTITION ... CONCURRENTLY` (PostgreSQL 14+, outside a transaction) |

## Breaks running code (HIGH)

| Statement | Safe pattern |
|---|---|
| `RENAME COLUMN`, `RENAME TO`, `RENAME TABLE`, `ALTER TYPE ... RENAME VALUE`, MySQL `CHANGE COLUMN old new ...` | add the new column, write to both, backfill, switch reads, then drop the old one; a view with the old name can bridge a table rename. Renaming an index or constraint is harmless |
| Alembic `op.rename_table`, `op.alter_column(..., new_column_name=...)` | as above |
| Django `RenameField`, `RenameModel`, `AlterModelTable`, and an `AlterField` that adds or changes `db_column` | keep the database name with `db_column`/`db_table` so only the Python name changes, or add-copy-switch-drop across releases. A `RenameField` on a field that already sets `db_column` (a `RenameModel` of a model that sets `db_table`) changes no database name: confirm with `sqlmigrate` and do not report it |
| Rails `rename_column`, `rename_table`, `t.rename` | as above |

## Framework calls

| Framework | Call | Severity and reason |
|---|---|---|
| Alembic | `op.add_column(..., nullable=False)` without `server_default` | HIGH: fails on rows |
| Alembic | `op.add_column(..., server_default=...)` with a volatile function (`sa.text("gen_random_uuid()")`) | HIGH: rewrite; `sa.func.now()` is LOW like `now()` |
| Alembic | `op.alter_column(..., type_=...)` | HIGH: rewrite (see the type rules for exceptions) |
| Alembic | `op.alter_column(..., nullable=False)` | HIGH: `SET NOT NULL` scan |
| Alembic | `op.create_index` or `op.drop_index` without `postgresql_concurrently=True` | HIGH for create, MEDIUM for drop; with the flag, the call must sit inside `with op.get_context().autocommit_block():` or it fails |
| Alembic | `op.create_foreign_key`, `op.create_check_constraint`, `op.create_unique_constraint`, `op.create_primary_key` | HIGH: validated or built under lock; use `op.execute` with `NOT VALID` / `USING INDEX` |
| Alembic | `op.execute("...")` | review the SQL inside with the SQL rules; inside an `autocommit_block` it runs outside the transaction |
| Alembic | `op.batch_alter_table` (SQLite) | MEDIUM: recreates and copies the whole table |
| Alembic | `op.bulk_insert`, `op.get_bind()` data changes | MEDIUM: data migration in the schema transaction |
| Django | `AddField` without `null=True`, `default=` or `db_default=` on an existing model | HIGH: fails on rows (a `ManyToManyField` adds a join table, not a column: no finding) |
| Django | `AddField` with a callable `default=` (`uuid.uuid4`, `timezone.now`) | MEDIUM: Django calls it once and writes that one value into every existing row; with `unique=True` the migration fails. Add the field nullable, backfill per row in `RunPython`, then make it non-null |
| Django | `AddField(..., db_default=...)` | the SQL `DEFAULT` rules apply: a constant or `Now()` is LOW, a volatile function rewrites |
| Django | `AddField` with `ForeignKey`/`OneToOneField` | HIGH: index and constraint under lock; use `db_constraint=False` and `db_index=False`, then add them safely |
| Django | `AddField(..., unique=True)` | HIGH: builds an index under lock |
| Django | `AddIndex`, `AlterIndexTogether` | HIGH: use `AddIndexConcurrently` (`django.contrib.postgres.operations`) with `atomic = False` |
| Django | `AddIndexConcurrently` or `RemoveIndexConcurrently` without `atomic = False` | HIGH: fails |
| Django | `AddConstraint`, `AlterUniqueTogether` | HIGH: a check is validated under ACCESS EXCLUSIVE, a unique constraint builds an index under lock; use `SeparateDatabaseAndState` with `RunSQL` (`NOT VALID` then `VALIDATE`, or a concurrent unique index then `USING INDEX`) |
| Django | `AlterField` | MEDIUM until the SQL is known; rate the SQL from `sqlmigrate`: making a field non-null (Django first updates the NULL rows when there is a default, then `SET NOT NULL`), changing the type or `max_length`, adding `unique` or `db_index`, changing `db_column` (a rename) |
| Django | `RemoveIndex` | MEDIUM: use `RemoveIndexConcurrently` |
| Django | `RunPython` | MEDIUM: in an atomic migration the whole data change holds its locks until the migration ends; batch it and give it a reverse function |
| Django | `RunSQL("...")` | review the SQL with the SQL rules (the migration's transaction applies) |
| Rails | `add_column ..., null: false` without `default:` | HIGH: fails on rows |
| Rails | `add_column ..., default: -> { "..." }` with a volatile function | HIGH: rewrite; `-> { "CURRENT_TIMESTAMP" }` or `now()` is LOW |
| Rails | `change_column` | HIGH: rewrite |
| Rails | `change_column_null ..., false` | HIGH: use `add_check_constraint ... validate: false`, `validate_check_constraint`, then `change_column_null` (with a fourth argument it also updates the NULL rows first) |
| Rails | `add_index`, or `t.index`/`t.references` inside `change_table`, without `algorithm: :concurrently` | HIGH; with it, the class needs `disable_ddl_transaction!` |
| Rails | `add_reference`/`add_belongs_to` | HIGH: builds an index (use `index: {algorithm: :concurrently}` with `disable_ddl_transaction!`), and with `foreign_key: true` validates under lock (add the reference without it, then `add_foreign_key ..., validate: false` and `validate_foreign_key` in a later migration) |
| Rails | `add_foreign_key`, `add_check_constraint` without `validate: false` | HIGH |
| Rails | `remove_index` without `algorithm: :concurrently` | MEDIUM |
| Rails | `execute "..."` or an `execute` with a heredoc | review the SQL with the SQL rules |

## Medium and low

| Statement | Severity |
|---|---|
| `DELETE` or `UPDATE` with `WHERE` | MEDIUM: batch large changes, keep a copy |
| `DROP INDEX` without `CONCURRENTLY` | MEDIUM: ACCESS EXCLUSIVE on the table, briefly |
| `DROP CONSTRAINT`, `DROP FOREIGN KEY`, `DROP PRIMARY KEY`, `DROP CHECK` | MEDIUM: bad data can be written from now on |
| `DROP VIEW`, `FUNCTION`, `PROCEDURE`, `TRIGGER`, `SEQUENCE`, `TYPE` | MEDIUM: check dependents |
| `ADD COLUMN ... REFERENCES` | MEDIUM: briefly takes SHARE ROW EXCLUSIVE on the referenced table (the new column is all NULL, so there is nothing to check) |
| A file with HIGH lock-taking statements and no `SET lock_timeout` | MEDIUM: start with `SET lock_timeout = '5s'` and retry on timeout (MySQL: `SET SESSION lock_wait_timeout = 5`) |
| `ADD COLUMN ... DEFAULT <constant>` | LOW: metadata-only on PostgreSQL 11+, a rewrite on older versions |
| `ADD COLUMN ... DEFAULT now()` or `CURRENT_TIMESTAMP` | LOW: evaluated once, so metadata-only on PostgreSQL 11+; every existing row gets the migration's timestamp, not its real creation time |
| `ALTER TYPE ... ADD VALUE` inside a transaction, value not used in it | LOW: fails before PostgreSQL 12 |
| `CREATE INDEX CONCURRENTLY` | LOW: it waits for older transactions to finish, and if it fails it leaves an INVALID index; drop that and retry (`IF NOT EXISTS` would keep the invalid one) |

## MySQL (InnoDB, 8.0)

MySQL DDL is not transactional: every DDL statement commits on its own, so a migration that fails
halfway stays half-applied, whatever the tool's transaction setting. Every `ALTER TABLE` first
waits for a metadata lock behind open transactions on the table, and every query that arrives
meanwhile queues behind it: set `lock_wait_timeout` low.

| Statement | Severity and why |
|---|---|
| `ADD COLUMN` | LOW: instant from 8.0.12 (at any position from 8.0.29); older versions rebuild the table in place |
| `ADD COLUMN ... NOT NULL` without `DEFAULT` | LOW: existing rows get the type's implicit default (`0`, `''`), which may be wrong |
| `MODIFY`/`CHANGE COLUMN` that changes the type, `CONVERT TO CHARACTER SET`, `ENGINE=` | HIGH: copies the table and blocks writes for the whole copy; for a large table use an online schema change tool (gh-ost, pt-online-schema-change). Lengthening a `VARCHAR` is in place as long as its byte length stays on the same side of 255 |
| `ADD FOREIGN KEY` | HIGH: copies the table unless `foreign_key_checks` is off (then in place, without checking existing rows) |
| `DROP PRIMARY KEY` without adding a new one | HIGH: copies the table |
| `ADD PRIMARY KEY`, `MODIFY ... NOT NULL` | MEDIUM: rebuilds the table in place; writes continue but it takes long |
| `CREATE INDEX`/`ADD INDEX` | LOW: built online, but add `ALGORITHM=INPLACE, LOCK=NONE` so it fails instead of locking if it cannot be |

## SQLite

| Statement | Severity and why |
|---|---|
| `ADD COLUMN` that is `PRIMARY KEY` or `UNIQUE`, has a non-constant default (`CURRENT_TIMESTAMP`, an expression), or is `NOT NULL` without a non-NULL default | HIGH: SQLite rejects it (recent versions accept the last two only on an empty table) |
| `DROP COLUMN` | CRITICAL; it also fails (SQLite 3.35+) if the column is indexed, part of a key or constraint, or used by a view or trigger |
| Any other change (type, nullability, constraints) | MEDIUM: needs a table rebuild: create a new table, copy the rows, drop the old one, rename. Alembic `batch_alter_table`, Django and Rails do it for you; the database is locked for writes during the copy |
| A hand-written rebuild with foreign keys enabled | HIGH: dropping the old table runs an implicit `DELETE` that can cascade into child tables. Run `PRAGMA foreign_keys = OFF` before the transaction starts (inside one it does nothing) and `PRAGMA foreign_key_check` before turning it back on |

## Which files run inside a transaction

| Tool | Default | Way out |
|---|---|---|
| Plain SQL file run with `psql` | each statement on its own, unless between explicit `BEGIN` and `COMMIT` (or run with `--single-transaction`) | — |
| Flyway (`V*__*.sql`) on PostgreSQL | each migration in a transaction. A migration made only of statements that cannot run in one (`CONCURRENTLY`, `VACUUM`) runs without one; a migration that mixes them with other statements fails unless `mixed=true` | put the statement in a migration of its own, or set `executeInTransaction=false` in a script configuration file beside it (`V3__name.sql.conf`). Since Flyway 9.1.2 its lock is held in a transaction by default, which `CREATE INDEX CONCURRENTLY` can wait on forever: set `postgresql.transactional.lock=false` |
| Liquibase formatted SQL | each changeset in a transaction | `runInTransaction:false` on the `--changeset` line |
| Prisma (`migration.sql`) on PostgreSQL | the file is sent as one batch, which PostgreSQL runs as one transaction | put the statement alone in a migration of its own |
| golang-migrate on PostgreSQL | no explicit transaction, but a file with several statements is sent as one batch and runs as one transaction | put the statement alone in its own `.up.sql` file, or add `x-multi-statement=true` to the database URL |
| goose | each migration in a transaction | `-- +goose NO TRANSACTION` |
| dbmate | each migration in a transaction | `-- migrate:up transaction:false` |
| Alembic on PostgreSQL | `upgrade()` in a transaction; by default every pending migration of the run shares one transaction, so locks from the first are held until the last finishes | `with op.get_context().autocommit_block():`; `transaction_per_migration=True` in `env.py` gives each migration its own |
| Django on PostgreSQL or SQLite | each migration atomic | `atomic = False` on the `Migration` class |
| Rails on PostgreSQL or SQLite | each migration in a transaction | `disable_ddl_transaction!` |
| Any tool on MySQL | DDL commits implicitly; a failed migration is not rolled back | — |
