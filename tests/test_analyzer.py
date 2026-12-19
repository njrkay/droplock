#!/usr/bin/env python3
"""Tests for the Droplock migration analyzer. Standard library only.

    python3 tests/test_analyzer.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skills", "review", "scripts", "analyze_migration.py")
sys.path.insert(0, os.path.dirname(SCRIPT))
import analyze_migration as am  # noqa: E402

FAILS: list = []
PASSES = 0


def check(name, cond, detail=""):
    global PASSES
    if cond:
        PASSES += 1
    else:
        FAILS.append(f"{name}: {str(detail)[:500]}")


def analyze_files(files: dict, dialect="auto"):
    with tempfile.TemporaryDirectory() as td:
        for rel, text in files.items():
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
        return am.analyze([td], dialect)


def rules_of(res):
    return {(f["rule"], f["severity"]) for f in res["findings"]}


def sql_case(name, sql, want=(), absent=(), dialect="postgres", fname="db/migrations/001_x.sql"):
    res = analyze_files({fname: sql}, dialect)
    got = rules_of(res)
    got_rules = {r for r, _ in got}
    for w in want:
        ok = w in got if isinstance(w, tuple) else w in got_rules
        check(name, ok, f"want {w}, got {sorted(got)}")
    for a in absent:
        check(name, a not in got_rules, f"did not want {a}, got {sorted(got)}")
    return res


# ---- data loss
sql_case("drop table", "DROP TABLE IF EXISTS users;", [("DROP-TABLE", "CRITICAL")])
sql_case("truncate", "TRUNCATE sessions;", [("TRUNCATE", "CRITICAL")])
sql_case("delete all", "DELETE FROM sessions;", [("DELETE-ALL-ROWS", "CRITICAL")])
sql_case("delete some", "DELETE FROM sessions WHERE expires < now();", [("DELETE-ROWS", "MEDIUM")], ["DELETE-ALL-ROWS"])
sql_case("drop column", "ALTER TABLE users DROP COLUMN legacy;", [("DROP-COLUMN", "CRITICAL")])
sql_case("drop column bare", "ALTER TABLE users DROP legacy;", [("DROP-COLUMN", "CRITICAL")])
sql_case("drop constraint is not a column", "ALTER TABLE users DROP CONSTRAINT users_email_key;", [("DROP-CONSTRAINT", "MEDIUM")], ["DROP-COLUMN"])
sql_case("update all", "UPDATE users SET plan = 'free';", [("UPDATE-ALL-ROWS", "HIGH")])

# ---- locks and rewrites (PostgreSQL)
sql_case("index not concurrent", "CREATE INDEX ix ON users (email);", [("INDEX-NOT-CONCURRENT", "HIGH")])
sql_case("index concurrent ok", "CREATE INDEX CONCURRENTLY ix ON users (email);", absent=["INDEX-NOT-CONCURRENT", "CONCURRENT-INDEX-IN-TRANSACTION"])
sql_case("index concurrent in tx", "BEGIN; CREATE INDEX CONCURRENTLY ix ON users (email); COMMIT;", [("CONCURRENT-INDEX-IN-TRANSACTION", "HIGH")])
sql_case("index on new table ok", "CREATE TABLE t (id int); CREATE INDEX ix ON t (id);", absent=["INDEX-NOT-CONCURRENT"])
sql_case("index on quoted schema table", 'CREATE TABLE "app"."t" (id int); CREATE UNIQUE INDEX ix ON app.t (id);', absent=["INDEX-NOT-CONCURRENT"])
sql_case("not null no default", "ALTER TABLE users ADD COLUMN tenant_id bigint NOT NULL;", [("ADD-NOT-NULL-NO-DEFAULT", "HIGH")])
sql_case("not null with default ok", "ALTER TABLE users ADD COLUMN active boolean NOT NULL DEFAULT true;",
         [("ADD-COLUMN-DEFAULT", "LOW")], ["ADD-NOT-NULL-NO-DEFAULT"])
sql_case("volatile default", "ALTER TABLE users ADD COLUMN created_at timestamptz DEFAULT now();", [("ADD-COLUMN-VOLATILE-DEFAULT", "HIGH")])
sql_case("uuid default", "ALTER TABLE users ADD COLUMN ext_id uuid NOT NULL DEFAULT gen_random_uuid();", [("ADD-COLUMN-VOLATILE-DEFAULT", "HIGH")])
sql_case("serial column", "ALTER TABLE users ADD COLUMN seq bigserial;", [("ADD-COLUMN-REWRITE", "HIGH")])
sql_case("nullable add ok", "ALTER TABLE users ADD COLUMN nickname text;", absent=["ADD-NOT-NULL-NO-DEFAULT", "ADD-COLUMN-REWRITE"])
sql_case("type change", "ALTER TABLE users ALTER COLUMN age TYPE bigint;", [("COLUMN-TYPE-CHANGE", "HIGH")])
sql_case("type to text", "ALTER TABLE users ALTER COLUMN name TYPE text;", [("TYPE-WIDENED", "LOW")], ["COLUMN-TYPE-CHANGE"])
sql_case("set not null", "ALTER TABLE users ALTER COLUMN email SET NOT NULL;", [("SET-NOT-NULL-SCAN", "HIGH")])
sql_case("fk without not valid", "ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (user_id) REFERENCES users(id);", [("CONSTRAINT-VALIDATION-LOCK", "HIGH")])
sql_case("fk not valid ok", "ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (user_id) REFERENCES users(id) NOT VALID;", absent=["CONSTRAINT-VALIDATION-LOCK"])
sql_case("check constraint", "ALTER TABLE orders ADD CONSTRAINT positive CHECK (total >= 0);", [("CONSTRAINT-VALIDATION-LOCK", "HIGH")])
sql_case("unique constraint", "ALTER TABLE users ADD CONSTRAINT u UNIQUE (email);", [("CONSTRAINT-BUILDS-INDEX", "HIGH")])
sql_case("unique using index ok", "ALTER TABLE users ADD CONSTRAINT u UNIQUE USING INDEX ix;", absent=["CONSTRAINT-BUILDS-INDEX"])
sql_case("rename column", "ALTER TABLE users RENAME COLUMN name TO full_name;", [("RENAME-BREAKS-CODE", "HIGH")])
sql_case("rename table", "ALTER TABLE users RENAME TO accounts;", [("RENAME-BREAKS-CODE", "HIGH")])
sql_case("drop index", "DROP INDEX ix;", [("DROP-INDEX-NOT-CONCURRENT", "MEDIUM")])
sql_case("vacuum full", "VACUUM FULL users;", [("TABLE-REWRITE-LOCK", "HIGH")])
sql_case("lock timeout missing", "ALTER TABLE users ALTER COLUMN email SET NOT NULL;", [("LOCK-TIMEOUT-MISSING", "MEDIUM")])
sql_case("lock timeout set", "SET lock_timeout = '5s'; ALTER TABLE users ALTER COLUMN email SET NOT NULL;", absent=["LOCK-TIMEOUT-MISSING"])
sql_case("several actions", "ALTER TABLE users ADD COLUMN a int, DROP COLUMN b, ALTER COLUMN c SET NOT NULL;",
         [("DROP-COLUMN", "CRITICAL"), ("SET-NOT-NULL-SCAN", "HIGH")])
sql_case("comments and strings ignored", "-- DROP TABLE users;\n/* TRUNCATE x; */ INSERT INTO log VALUES ('DROP TABLE users');",
         absent=["DROP-TABLE", "TRUNCATE"])
sql_case("dollar quoted body ignored", "CREATE FUNCTION f() RETURNS void AS $$ BEGIN DELETE FROM t; END $$ LANGUAGE plpgsql;",
         absent=["DELETE-ALL-ROWS"])
sql_case("enum rename", "ALTER TYPE status RENAME VALUE 'old' TO 'new';", [("RENAME-BREAKS-CODE", "HIGH")])

# ---- migration tool formats
sql_case("goose up only", "-- +goose Up\nCREATE INDEX CONCURRENTLY ix ON t (a);\n-- +goose Down\nDROP TABLE t;\n",
         [("CONCURRENT-INDEX-IN-TRANSACTION", "HIGH")], ["DROP-TABLE"])
sql_case("goose no transaction", "-- +goose NO TRANSACTION\n-- +goose Up\nCREATE INDEX CONCURRENTLY ix ON t (a);\n",
         absent=["CONCURRENT-INDEX-IN-TRANSACTION"])
sql_case("dbmate transaction false", "-- migrate:up transaction:false\nCREATE INDEX CONCURRENTLY ix ON t (a);\n-- migrate:down\nDROP INDEX ix;\n",
         absent=["CONCURRENT-INDEX-IN-TRANSACTION", "DROP-INDEX-NOT-CONCURRENT"])
sql_case("flyway wraps in tx", "CREATE INDEX CONCURRENTLY ix ON t (a);", [("CONCURRENT-INDEX-IN-TRANSACTION", "HIGH")],
         fname="db/migration/V2__index.sql")
sql_case("prisma wraps in tx", "CREATE INDEX CONCURRENTLY ix ON t (a);", [("CONCURRENT-INDEX-IN-TRANSACTION", "HIGH")],
         fname="prisma/migrations/20261219_x/migration.sql")
res = analyze_files({"db/migrations/002_x.down.sql": "DROP TABLE t;", "db/migrations/002_x.up.sql": "CREATE TABLE t (a int);"})
check("down files skipped", not res["findings"] and len(res["files_skipped"]) == 1, res)

# ---- MySQL
sql_case("mysql modify", "ALTER TABLE `users` MODIFY COLUMN age BIGINT;", [("COLUMN-TYPE-CHANGE", "HIGH")], dialect="auto")
sql_case("mysql index online", "ALTER TABLE `users` ADD INDEX ix (email);", absent=["INDEX-NOT-CONCURRENT"], dialect="auto")
sql_case("mysql create index", "CREATE INDEX ix ON `users` (email);", [("INDEX-ONLINE-UNSPECIFIED", "LOW")], ["INDEX-NOT-CONCURRENT"], dialect="auto")

# ---- Alembic
ALEMBIC = '''from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column("users", sa.Column("tier", sa.String(), nullable=False))
    op.add_column("users", sa.Column("ok", sa.Integer(), nullable=False, server_default="0"))
    op.create_index("ix_tier", "users", ["tier"])
    with op.get_context().autocommit_block():
        op.create_index("ix_c", "users", ["c"], postgresql_concurrently=True)
    op.execute("ALTER TABLE users RENAME COLUMN name TO full_name")
    op.create_table("new_t", sa.Column("id", sa.Integer()))
    op.create_index("ix_new", "new_t", ["id"])


def downgrade():
    op.drop_table("users")
'''
res = analyze_files({"alembic/versions/a1_x.py": ALEMBIC})
got = rules_of(res)
check("alembic not null", ("ADD-NOT-NULL-NO-DEFAULT", "HIGH") in got, got)
check("alembic one not-null finding", sum(1 for f in res["findings"] if f["rule"] == "ADD-NOT-NULL-NO-DEFAULT") == 1, res["findings"])
check("alembic index", sum(1 for f in res["findings"] if f["rule"] == "INDEX-NOT-CONCURRENT") == 1, res["findings"])
check("alembic concurrent in autocommit ok", ("CONCURRENT-INDEX-IN-TRANSACTION", "HIGH") not in got, got)
check("alembic execute sql", ("RENAME-BREAKS-CODE", "HIGH") in got, got)
check("alembic downgrade ignored", ("DROP-TABLE", "CRITICAL") not in got, got)
check("alembic line numbers", any(f["line"] == 6 and f["rule"] == "ADD-NOT-NULL-NO-DEFAULT" for f in res["findings"]), res["findings"])

# ---- Django
DJANGO = '''from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("shop", "0001_initial")]
    operations = [
        migrations.CreateModel(name="Coupon", fields=[("id", models.AutoField(primary_key=True))]),
        migrations.AddField(model_name="coupon", name="code", field=models.CharField(max_length=20)),
        migrations.AddField(model_name="order", name="ref", field=models.CharField(max_length=20)),
        migrations.AddField(model_name="order", name="note", field=models.TextField(null=True)),
        migrations.RemoveField(model_name="order", name="legacy"),
        migrations.AddIndex(model_name="order", index=models.Index(fields=["ref"], name="ref_idx")),
        migrations.RunSQL("TRUNCATE shop_cache", reverse_sql=migrations.RunSQL.noop),
    ]
'''
res = analyze_files({"shop/migrations/0002_x.py": DJANGO})
got = rules_of(res)
check("django remove field", ("DROP-COLUMN", "CRITICAL") in got, got)
check("django add field on existing model", sum(1 for f in res["findings"] if f["rule"] == "ADD-NOT-NULL-NO-DEFAULT") == 1, res["findings"])
check("django add index", ("INDEX-NOT-CONCURRENT", "HIGH") in got, got)
check("django runsql", ("TRUNCATE", "CRITICAL") in got, got)

# ---- Rails
RAILS = '''class AddStuff < ActiveRecord::Migration[7.1]
  disable_ddl_transaction!

  def change
    create_table :coupons do |t|
      t.string :code
    end
    add_index :coupons, :code
    add_column :users, :x, :string, null: false
    add_column :users, :y, :integer, null: false, default: 0
    add_index :users, :x, algorithm: :concurrently
    add_foreign_key :orders, :users
    add_foreign_key :orders, :shops, validate: false
    remove_column :users, :legacy, :string
    execute <<~SQL
      UPDATE users SET y = 1;
    SQL
  end

  def down
    drop_table :coupons
  end
end
'''
res = analyze_files({"db/migrate/20261219000000_add_stuff.rb": RAILS})
got = rules_of(res)
check("rails new table index ok", not any(f["rule"] == "INDEX-NOT-CONCURRENT" for f in res["findings"]), res["findings"])
check("rails not null", sum(1 for f in res["findings"] if f["rule"] == "ADD-NOT-NULL-NO-DEFAULT") == 1, res["findings"])
check("rails fk", sum(1 for f in res["findings"] if f["rule"] == "CONSTRAINT-VALIDATION-LOCK") == 1, res["findings"])
check("rails remove column", ("DROP-COLUMN", "CRITICAL") in got, got)
check("rails heredoc sql", ("UPDATE-ALL-ROWS", "HIGH") in got, got)
check("rails down ignored", ("DROP-TABLE", "CRITICAL") not in got, got)

# ---- verdicts, marker, command line
check("verdict block", am.verdict([{"severity": "CRITICAL"}]) == "BLOCK")
check("verdict ok", am.verdict([{"severity": "LOW"}]) == "OK")
with tempfile.TemporaryDirectory() as td:
    os.makedirs(os.path.join(td, "db", "migrations"))
    for name, body in (("001_a.sql", "CREATE TABLE a (id int);"), ("002_b.sql", "ALTER TABLE a ADD COLUMN b int;"),
                       ("010_c.sql", "SELECT 1;")):
        with open(os.path.join(td, "db", "migrations", name), "w", encoding="utf-8") as fh:
            fh.write(body)
    r = subprocess.run([sys.executable, SCRIPT, td, "--record", td, "--format", "json", "--exit-code"],
                       capture_output=True, text=True, encoding="utf-8")
    check("cli ok exit 0", r.returncode == 0, r.stdout + r.stderr)
    out = json.loads(r.stdout)
    check("cli marker", out.get("marker", {}).get("files_fingerprinted") == 3, out.get("marker"))
    with open(os.path.join(td, ".droplock", "review"), encoding="utf-8") as fh:
        marker = fh.read().splitlines()
    files = [ln.split(" ", 2)[2] for ln in marker if ln.startswith("file ")]
    check("marker order", files == ["db/migrations/001_a.sql", "db/migrations/002_b.sql", "db/migrations/010_c.sql"], files)
    check("marker gitignore", os.path.isfile(os.path.join(td, ".droplock", ".gitignore")))
    with open(os.path.join(td, "db", "migrations", "003_d.sql"), "w", encoding="utf-8") as fh:
        fh.write("DROP TABLE a;")
    r = subprocess.run([sys.executable, SCRIPT, td, "--exit-code"], capture_output=True, text=True, encoding="utf-8")
    check("cli block exit 2", r.returncode == 2 and r.stdout.startswith("Droplock: BLOCK"), r.stdout[:200])
    r = subprocess.run([sys.executable, SCRIPT, os.path.join(td, "nope")], capture_output=True, text=True, encoding="utf-8")
    check("cli missing exit 3", r.returncode == 3, r.stderr)

for f in FAILS:
    print("FAIL ", f)
print(f"{PASSES} passed, {len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
