#!/usr/bin/env python3
"""Droplock: review database migrations before they run.

    python3 analyze_migration.py PATH [PATH ...] [--dialect auto|postgres|mysql|sqlite]
                                 [--format text|json] [--exit-code]
                                 [--record ROOT [--glob PATTERN ...]]

PATH is a migration file or a directory of them: plain SQL (Flyway, golang-migrate, goose,
dbmate, Prisma, Liquibase SQL), Alembic and Django migrations (Python), Rails migrations (Ruby).
Only the "up" direction is reviewed. Standard library only, no database connection, no network.

Findings are rated CRITICAL (data is destroyed), HIGH (a long lock, a table rewrite, a failure on
a non-empty table, or a change that breaks running application code), MEDIUM and LOW. Verdict:
BLOCK on any critical finding, WARN on any high, REVIEW on any medium, otherwise OK.
With --exit-code: 2 BLOCK, 1 WARN, 0 otherwise, 3 unreadable input.

--record ROOT writes ROOT/.droplock/review: the verdict and the SHA-256 of every migration file
in the project, which the Droplock gate checks before letting a migrate command run.
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob as globmod
import hashlib
import json
import os
import re
import sys

SEV = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
SEV_RANK = {s: i for i, s in enumerate(SEV)}

DISCOVERY_GLOBS = [
    "db/migrate/*.rb",
    "prisma/migrations/*/migration.sql",
    "migrations/*.sql", "migrations/*/*.sql", "db/migrations/*.sql", "db/migration/*.sql", "sql/migrations/*.sql",
    "database/migrations/*.sql", "supabase/migrations/*.sql", "src/main/resources/db/migration/*.sql",
    "migrations/versions/*.py", "alembic/versions/*.py",
    "*/migrations/0*.py", "*/*/migrations/0*.py",
]
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".terraform", "vendor", "target", "build", "dist"}


class Finding(dict):
    pass


def finding(sev, rule, file, line, stmt, why, fix=None):
    excerpt = re.sub(r"\s+", " ", stmt).strip()
    if len(excerpt) > 160:
        excerpt = excerpt[:157] + "..."
    f = Finding(severity=sev, rule=rule, file=file, line=line, statement=excerpt, why=why)
    if fix:
        f["fix"] = fix
    return f


# ---------------------------------------------------------------- SQL splitting
DOLLAR_TAG = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def split_sql(text: str, base_line: int = 1, backslash: bool = False):
    """Yield (statement, line) for each top-level statement, ignoring comments and quoted text.
    backslash: a backslash escapes the next character inside quotes (MySQL's default)."""
    i, n, start, line, stmt_line = 0, len(text), 0, base_line, None
    buf = []
    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
        if text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            buf.append(" ")
            i = j
            continue
        if text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth += 1
                    j += 2
                elif text.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    if text[j] == "\n":
                        line += 1
                    j += 1
            buf.append(" ")
            i = j
            continue
        if c in "'\"`":
            j = i + 1
            esc = c != "`" and backslash or c == "'" and i > 0 and text[i - 1] in "eE"
            while j < n:
                if text[j] == "\n":
                    line += 1
                if esc and text[j] == "\\":
                    j += 2
                    continue
                if text[j] == c:
                    if j + 1 < n and text[j + 1] == c:
                        j += 2
                        continue
                    break
                j += 1
            if stmt_line is None:
                stmt_line = line
            buf.append(text[i:j + 1])
            i = j + 1
            continue
        if c == "$":
            m = None if backslash else DOLLAR_TAG.match(text, i)
            if m:
                tag = m.group(0)
                j = text.find(tag, i + len(tag))
                j = n if j < 0 else j + len(tag)
                line += text.count("\n", i + 1, j)
                if stmt_line is None:
                    stmt_line = line
                buf.append(text[i:j])
                i = j
                continue
        if c == ";":
            s = "".join(buf).strip()
            if s:
                yield s, stmt_line or line
            buf, stmt_line = [], None
            i += 1
            continue
        if not c.isspace() and stmt_line is None:
            stmt_line = line
        buf.append(c)
        i += 1
    s = "".join(buf).strip()
    if s:
        yield s, stmt_line or line


def up_section(text: str):
    """For goose and dbmate files, the text of the up migration and whether it runs in a transaction."""
    m = re.search(r"^--\s*\+goose\s+Up\b.*$", text, re.M | re.I)
    if m:
        end = re.search(r"^--\s*\+goose\s+Down\b", text[m.end():], re.M | re.I)
        body = text[m.end(): m.end() + end.start()] if end else text[m.end():]
        no_tx = re.search(r"^--\s*\+goose\s+NO\s+TRANSACTION", text, re.M | re.I) is not None
        return body, text[:m.end()].count("\n") + 1, not no_tx
    m = re.search(r"^--\s*migrate:up\b(.*)$", text, re.M | re.I)
    if m:
        end = re.search(r"^--\s*migrate:down\b", text[m.end():], re.M | re.I)
        body = text[m.end(): m.end() + end.start()] if end else text[m.end():]
        no_tx = "transaction:false" in m.group(1).replace(" ", "").lower()
        return body, text[:m.end()].count("\n") + 1, not no_tx
    return None


# ---------------------------------------------------------------- SQL rules
# Volatile functions: a default using one is computed per row, so adding the column rewrites the table.
# now(), CURRENT_TIMESTAMP and the other transaction-time functions are stable, not volatile: PostgreSQL 11+
# evaluates them once and stores the value without a rewrite (every existing row gets the migration's time).
VOLATILE = re.compile(r"\b(CLOCK_TIMESTAMP|RANDOM|GEN_RANDOM_UUID|UUIDV[47]|UUID_GENERATE_V[14]|UUID_GENERATE_V1MC|"
                      r"NEXTVAL|TIMEOFDAY)\b", re.I)
STABLE_TIME = re.compile(r"\b(NOW|CURRENT_TIMESTAMP|CURRENT_DATE|LOCALTIMESTAMP|STATEMENT_TIMESTAMP|TRANSACTION_TIMESTAMP)\b", re.I)
NON_TX = re.compile(r"^(CREATE (UNIQUE )?INDEX CONCURRENTLY|DROP INDEX CONCURRENTLY|REINDEX .*CONCURRENTLY|VACUUM|"
                    r"ALTER TABLE .* DETACH PARTITION .* CONCURRENTLY)\b")
IDENT = r'(?:"[^"]+"|`[^`]+`|[\w$]+)(?:\.(?:"[^"]+"|`[^`]+`|[\w$]+))?'


def ident(s: str) -> str:
    s = s.split(".")[-1]
    return s.strip('"`').lower()


def strip_strings(s: str, backslash: bool = False) -> str:
    """Blank out quoted literals so keywords inside them do not match."""
    if backslash:
        return re.sub(r"'(?:[^'\\]|\\.|'')*'", "''", s, flags=re.S)
    return re.sub(r"'(?:[^']|'')*'|\$([A-Za-z_]*)\$.*?\$\1\$", "''", s, flags=re.S)


def sql_rules(stmt: str, file: str, line: int, ctx: dict):
    """Rules for one SQL statement. ctx carries dialect, transaction state, tables created earlier."""
    out = []
    pg = ctx["dialect"] == "postgres"
    my = ctx["dialect"] == "mysql"
    s = strip_strings(stmt, my)
    u = re.sub(r"\s+", " ", s.upper()).strip()
    add = lambda *a, **k: out.append(finding(*a[:2], file, line, stmt, *a[2:], **k))  # noqa: E731

    if pg and re.match(r"^DO\b", u):
        # an anonymous code block runs at once: review the statements in its body
        m = DOLLAR_TAG.search(stmt)
        if m:
            end = stmt.find(m.group(0), m.end())
            inner = stmt[m.end(): end if end >= 0 else len(stmt)]
            sub = dict(ctx, in_tx=True, default_tx=True)
            for piece, ln in split_sql(inner):
                piece = plpgsql_statement(piece)
                if piece:
                    out.extend(sql_rules(piece, file, line + ln - 1, sub))
            ctx["locking"] = ctx["locking"] or sub["locking"]
        return out
    if re.match(r"^(BEGIN|START TRANSACTION)\b", u):
        ctx["in_tx"] = True
        return out
    if re.match(r"^(COMMIT|END|ROLLBACK)\b", u):
        ctx["in_tx"] = ctx["default_tx"]
        return out
    if re.match(r"^SET (SESSION |LOCAL )?(LOCK_TIMEOUT|INNODB_LOCK_WAIT_TIMEOUT|LOCK_WAIT_TIMEOUT)\b", u):
        ctx["lock_timeout"] = True
        return out
    m = re.match(r"^CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?(?:UNLOGGED|TEMP|TEMPORARY)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(" + IDENT + ")",
                 s.strip(), re.I)
    if m:
        ctx["created"].add(ident(m.group(1)))
        return out

    if re.match(r"^DROP TABLE\b", u):
        names = re.sub(r"^DROP TABLE (IF EXISTS )?|\s+(CASCADE|RESTRICT)$", "", s.strip(), flags=re.I)
        tables = [ident(t.strip()) for t in names.split(",") if t.strip()]
        if tables and all(t in ctx["created"] for t in tables):
            return out   # a table created earlier in this same migration, such as a temporary one
        add("CRITICAL", "DROP-TABLE", "drops the table and every row in it; this cannot be undone without a backup",
            "rename the table first and drop it in a later release once nothing reads it; take a backup")
        return out
    if re.match(r"^DROP (SCHEMA|DATABASE)\b", u):
        add("CRITICAL", "DROP-SCHEMA", "drops a whole schema or database with all its data")
        return out
    if re.match(r"^TRUNCATE\b", u):
        add("CRITICAL", "TRUNCATE", "deletes every row in the table")
        return out
    if re.match(r"^DELETE FROM\b", u):
        if " WHERE " not in f" {u} ":
            add("CRITICAL", "DELETE-ALL-ROWS", "deletes every row in the table (no WHERE clause)",
                "add a WHERE clause; if you mean to empty the table, say so explicitly and back it up first")
        else:
            add("MEDIUM", "DELETE-ROWS", "deletes data; large deletes hold row locks and bloat the table",
                "delete in batches (by primary key ranges) and keep a copy of what is removed")
        return out
    if re.match(r"^UPDATE\b", u):
        if " WHERE " not in f" {u} ":
            add("HIGH", "UPDATE-ALL-ROWS", "rewrites every row in one statement: the old values are lost and every row stays locked until it commits",
                "backfill in batches outside the schema migration, and keep the old values until checked")
        else:
            add("MEDIUM", "UPDATE-ROWS", "changes data in place; the old values are not kept",
                "run large backfills in batches outside the schema migration")
        return out

    if re.match(r"^CREATE (UNIQUE )?INDEX\b", u):
        tbl = re.search(r"\bON\s+(?:ONLY\s+)?(" + IDENT + ")", s, re.I)
        new_table = tbl is not None and ident(tbl.group(1)) in ctx["created"]
        if " CONCURRENTLY " in f" {u} ":
            if ctx["in_tx"] and pg:
                add("HIGH", "CONCURRENT-INDEX-IN-TRANSACTION",
                    "CREATE INDEX CONCURRENTLY cannot run inside a transaction block; this migration will fail",
                    ctx["no_tx_hint"])
        elif pg and not new_table and " ON ONLY " in f" {u} ":
            add("MEDIUM", "INDEX-ON-ONLY",
                "on a partitioned table this only creates the parent's index (quick); on a plain table it builds the index while blocking writes",
                "for a partitioned table, CREATE INDEX CONCURRENTLY on each partition, then ALTER INDEX ... ATTACH PARTITION")
        elif pg and not new_table:
            add("HIGH", "INDEX-NOT-CONCURRENT",
                "builds the index while blocking every write to the table (SHARE lock) until it finishes",
                "use CREATE INDEX CONCURRENTLY, in a migration that does not run inside a transaction")
        elif my and not new_table and "LOCK=NONE" not in u.replace(" ", ""):
            add("LOW", "INDEX-ONLINE-UNSPECIFIED", "InnoDB usually builds indexes online, but nothing guarantees it here",
                "add ALGORITHM=INPLACE, LOCK=NONE so the statement fails instead of locking the table")
        ctx["locking"] = ctx["locking"] or (pg and not new_table and " CONCURRENTLY " not in f" {u} ")
        return out
    if re.match(r"^DROP INDEX\b", u):
        if pg and " CONCURRENTLY " not in f" {u} ":
            add("MEDIUM", "DROP-INDEX-NOT-CONCURRENT", "takes an ACCESS EXCLUSIVE lock on the table while the index is dropped; queries that relied on it slow down",
                "use DROP INDEX CONCURRENTLY outside a transaction")
        elif pg and ctx["in_tx"]:
            add("HIGH", "CONCURRENT-INDEX-IN-TRANSACTION", "DROP INDEX CONCURRENTLY cannot run inside a transaction block", ctx["no_tx_hint"])
        return out
    if re.match(r"^REINDEX\b", u):
        if " CONCURRENTLY" not in u:
            add("HIGH", "REINDEX-LOCKS", "blocks writes (and reads that use the index) until it finishes", "use REINDEX CONCURRENTLY (PostgreSQL 12+)")
        elif pg and ctx["in_tx"]:
            add("HIGH", "CONCURRENT-INDEX-IN-TRANSACTION", "REINDEX CONCURRENTLY cannot run inside a transaction block; this migration will fail",
                ctx["no_tx_hint"])
        return out
    if re.match(r"^(VACUUM (\(.*FULL.*\)|FULL)|CLUSTER)\b", u):
        add("HIGH", "TABLE-REWRITE-LOCK", "rewrites the whole table under an ACCESS EXCLUSIVE lock", "use pg_repack, or run it in a maintenance window")
        return out
    if pg and re.match(r"^VACUUM\b", u) and ctx["in_tx"]:
        add("HIGH", "VACUUM-IN-TRANSACTION", "VACUUM cannot run inside a transaction block; this migration will fail", ctx["no_tx_hint"])
        return out
    if re.match(r"^LOCK (TABLE )?", u):
        add("HIGH", "EXPLICIT-LOCK", "takes an explicit table lock for the rest of the transaction")
        return out
    if re.match(r"^DROP (VIEW|MATERIALIZED VIEW|FUNCTION|PROCEDURE|TRIGGER|SEQUENCE|TYPE)\b", u):
        add("MEDIUM", "DROP-OBJECT", "drops an object that queries or application code may still use",
            "check that nothing depends on it; with CASCADE, dependent objects go too")
        return out
    if re.match(r"^ALTER TYPE\b", u):
        if " RENAME VALUE " in u or " RENAME TO " in u:
            add("HIGH", "RENAME-BREAKS-CODE", "renames an enum value or type that running application code still uses",
                "add the new value, migrate the data and code, then stop using the old one")
        elif " ADD VALUE " in u and ctx["in_tx"]:
            add("LOW", "ENUM-ADD-IN-TRANSACTION", "PostgreSQL before 12 cannot add an enum value inside a transaction, and the new value cannot be used in the same transaction")
        return out
    if re.match(r"^(ALTER TABLE|RENAME TABLE)\b", u):
        out.extend(alter_table(stmt, s, u, file, line, ctx))
        return out
    return out


PLPGSQL_PREFIX = re.compile(r"(?is)^(?:<<\w+>>|DECLARE\b.*?\bBEGIN\b|BEGIN\b|ELSE\b|LOOP\b|EXCEPTION\b|"
                            r"(?:IF|ELSIF|ELSEIF|WHEN)\b.*?\bTHEN\b|(?:FOR|WHILE)\b.*?\bLOOP\b)\s*")


def plpgsql_statement(piece: str) -> str:
    """The SQL statement inside one PL/pgSQL statement of a DO block, or "" for control statements."""
    s = piece.strip()
    while True:
        m = PLPGSQL_PREFIX.match(s)
        if not m or not m.group(0):
            break
        s = s[m.end():]
    m = re.match(r"(?is)^EXECUTE\s+'((?:[^']|'')*)'", s)
    if m:
        s = m.group(1).replace("''", "'")
    if re.match(r"(?i)^(END|RAISE|PERFORM|RETURN|NULL|GET|COMMIT|ROLLBACK|EXIT|CONTINUE|DECLARE|[\w.]+\s*:=)\b", s):
        return ""
    return s


def split_actions(body: str):
    """Split the action list of ALTER TABLE on top-level commas."""
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


def alter_table(stmt, s, u, file, line, ctx):
    out = []
    pg = ctx["dialect"] == "postgres"
    my = ctx["dialect"] == "mysql"
    add = lambda *a, **k: out.append(finding(*a[:2], file, line, stmt, *a[2:], **k))  # noqa: E731
    if u.startswith("RENAME TABLE"):
        add("HIGH", "RENAME-BREAKS-CODE", "renames a table that running application code still queries",
            "create a view with the old name for the transition, or rename in a later release")
        return out
    m = re.match(r"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(" + IDENT + r")\s+(.*)$", s.strip(), re.I | re.S)
    if not m:
        return out
    table = ident(m.group(1))
    new_table = table in ctx["created"]
    for act in split_actions(m.group(2)):
        a = re.sub(r"\s+", " ", act.upper()).strip()
        if re.match(r"(DROP|TRUNCATE) PARTITION\b", a):
            add("CRITICAL", "DROP-PARTITION", "drops or empties partitions and every row in them",
                "detach or exchange the partition and keep it until the data is confirmed unneeded; take a backup")
        elif re.match(r"DETACH PARTITION\b", a):
            if " CONCURRENTLY" in a:
                if pg and ctx["in_tx"]:
                    add("HIGH", "CONCURRENT-INDEX-IN-TRANSACTION", "DETACH PARTITION ... CONCURRENTLY cannot run inside a transaction block",
                        ctx["no_tx_hint"])
            elif pg:
                add("MEDIUM", "DETACH-PARTITION-LOCK", "takes an ACCESS EXCLUSIVE lock on the parent table; its rows disappear from queries on the parent",
                    "use DETACH PARTITION ... CONCURRENTLY (PostgreSQL 14+) outside a transaction")
        elif re.match(r"ATTACH PARTITION\b", a):
            if pg and not new_table:
                add("MEDIUM", "ATTACH-PARTITION-SCAN",
                    "scans the new partition (and the default partition, if any) under lock to check the partition bound",
                    "first add a CHECK constraint matching the bound with NOT VALID and VALIDATE it, so the attach skips the scan; drop the CHECK after")
        elif a.startswith("DROP COLUMN") or (a.startswith("DROP ") and not re.match(r"DROP (CONSTRAINT|INDEX|KEY|PRIMARY|FOREIGN|CHECK|DEFAULT|NOT NULL|IDENTITY|EXPRESSION)", a)):
            add("CRITICAL", "DROP-COLUMN", "drops a column and all of its data; running code that still reads or writes it fails",
                "stop using the column in code first, deploy, then drop it in a later migration; back it up if the data matters")
        elif a.startswith("RENAME COLUMN") or (a.startswith("RENAME ") and " TO " in a and not re.match(r"RENAME (CONSTRAINT|INDEX|KEY)\b", a)) \
                or a.startswith("CHANGE ") and my:
            if my and a.startswith("CHANGE "):
                add("HIGH", "COLUMN-REWRITE", "CHANGE COLUMN renames or retypes the column; MySQL may copy the whole table and running code using the old name fails",
                    "add a new column, backfill, switch code, then drop the old one")
            else:
                add("HIGH", "RENAME-BREAKS-CODE", "renames a column or table that running application code still uses; every running instance fails until it is redeployed",
                    "add the new column, write to both, backfill, switch reads, then drop the old one")
        elif re.match(r"ALTER (COLUMN )?\S+ (SET DATA )?TYPE ", a) or (my and a.startswith("MODIFY")):
            target = re.search(r"TYPE (\w+(?: VARYING)?(?:\(\s*\d+\s*\))?)", a)
            t = target.group(1) if target else ""
            if pg and (t == "TEXT" or t.startswith("VARCHAR") and "(" not in t or t == "CHARACTER VARYING"):
                add("LOW", "TYPE-WIDENED", "from varchar to text or unbounded varchar is metadata-only in PostgreSQL; from any other type it rewrites the table")
            elif pg and re.match(r"(VARCHAR|CHARACTER VARYING)\(", t):
                add("MEDIUM", "TYPE-VARCHAR-LENGTH", "lengthening a varchar is metadata-only in PostgreSQL; shortening it, or changing from another type, rewrites the table under an ACCESS EXCLUSIVE lock",
                    "check the column's current type; to shorten it, add a CHECK (length(col) <= n) NOT VALID and validate it instead")
            else:
                add("HIGH", "COLUMN-TYPE-CHANGE", "changing a column's type rewrites the whole table and blocks reads and writes while it runs; values that do not convert make it fail",
                    "add a new column with the new type, backfill in batches, switch code, then drop the old column")
        elif re.match(r"ALTER (COLUMN )?\S+ SET NOT NULL", a):
            if not new_table:
                add("HIGH", "SET-NOT-NULL-SCAN", "checks every row under an ACCESS EXCLUSIVE lock, blocking reads and writes; it fails if any row is NULL",
                    "add CHECK (col IS NOT NULL) NOT VALID, VALIDATE CONSTRAINT in a separate step, then SET NOT NULL (PostgreSQL 12+ skips the scan)")
        elif a.startswith("ADD") and not re.match(r"ADD (CONSTRAINT|PRIMARY|UNIQUE|FOREIGN|CHECK|INDEX|KEY|FULLTEXT|SPATIAL)", a):
            out.extend(add_column(stmt, a, file, line, ctx, new_table))
        elif re.match(r"ADD (CONSTRAINT \S+ )?(FOREIGN KEY|CHECK)", a):
            kind = "foreign key" if "FOREIGN KEY" in a else "check constraint"
            if pg and "NOT VALID" not in a and not new_table:
                add("HIGH", "CONSTRAINT-VALIDATION-LOCK",
                    "adding a foreign key checks every existing row while blocking writes to both tables (SHARE ROW EXCLUSIVE)"
                    if kind == "foreign key" else
                    "adding a check constraint checks every existing row under an ACCESS EXCLUSIVE lock, blocking reads and writes",
                    "add it with NOT VALID, then run ALTER TABLE ... VALIDATE CONSTRAINT in a separate transaction (it takes a lock that allows reads and writes)")
            ctx["locking"] = True
        elif re.match(r"ADD (CONSTRAINT \S+ )?(UNIQUE|PRIMARY KEY)", a):
            if pg and "USING INDEX" not in a and not new_table:
                add("HIGH", "CONSTRAINT-BUILDS-INDEX", "builds a unique index while blocking reads and writes; it fails if duplicates exist",
                    "CREATE UNIQUE INDEX CONCURRENTLY first, then ADD CONSTRAINT ... USING INDEX")
            ctx["locking"] = True
        elif a.startswith("DROP CONSTRAINT") or a.startswith("DROP FOREIGN KEY") or a.startswith("DROP PRIMARY KEY") or a.startswith("DROP CHECK"):
            add("MEDIUM", "DROP-CONSTRAINT", "removes a constraint; bad data can be written from now on")
        elif re.match(r"SET (TABLESPACE|LOGGED|UNLOGGED)", a) or a.startswith("ENGINE"):
            add("HIGH", "TABLE-REWRITE-LOCK", "rewrites the whole table under an exclusive lock")
        elif a.startswith("ALTER COLUMN") and "DROP NOT NULL" in a:
            pass
        if not new_table and pg:
            ctx["locking"] = True
    return out


def add_column(stmt, a, file, line, ctx, new_table):
    out = []
    pg = ctx["dialect"] == "postgres"
    add = lambda *x, **k: out.append(finding(*x[:2], file, line, stmt, *x[2:], **k))  # noqa: E731
    if new_table:
        return out
    my = ctx["dialect"] == "mysql"
    has_default = " DEFAULT " in f" {a} " and not re.search(r"\bDEFAULT NULL\b", a)
    not_null = re.search(r"(?<!IS )NOT NULL", a) is not None
    if re.search(r"\b(BIG|SMALL)?SERIAL\b|GENERATED (ALWAYS|BY DEFAULT) AS IDENTITY|GENERATED ALWAYS AS \(.*\) STORED", a):
        add("HIGH", "ADD-COLUMN-REWRITE", "a serial, identity or stored generated column fills every existing row, rewriting the table under an exclusive lock",
            "add a plain nullable column, backfill in batches, then add the default or constraint")
    elif has_default and VOLATILE.search(a):
        add("HIGH", "ADD-COLUMN-VOLATILE-DEFAULT", "a default that is computed per row (now(), random(), a UUID) rewrites the whole table under an exclusive lock",
            "add the column without a default (or with a constant), backfill in batches, then set the default")
    elif not_null and not has_default and my:
        add("LOW", "ADD-NOT-NULL-IMPLICIT-DEFAULT", "MySQL fills existing rows with the type's implicit default (0, '', a zero date)",
            "give the column an explicit default if those values would be wrong")
    elif not_null and not has_default:
        add("HIGH", "ADD-NOT-NULL-NO-DEFAULT", "adding a NOT NULL column without a default fails on any table that already has rows",
            "add it nullable (or with a constant default), backfill, then add NOT NULL")
    elif has_default and pg and STABLE_TIME.search(a):
        add("LOW", "ADD-COLUMN-DEFAULT", "now()/CURRENT_TIMESTAMP is evaluated once: metadata-only on PostgreSQL 11 and later, and every existing row "
            "gets the migration's timestamp; older versions rewrite the table")
    elif has_default and pg:
        add("LOW", "ADD-COLUMN-DEFAULT", "a constant default is metadata-only on PostgreSQL 11 and later; older versions rewrite the table")
    if re.search(r"\bREFERENCES\b", a) and pg:
        add("MEDIUM", "ADD-COLUMN-FOREIGN-KEY", "the new foreign key locks the referenced table against writes while it is added",
            "add the column first, then the constraint with NOT VALID and a separate VALIDATE")
    if re.search(r"\b(UNIQUE|PRIMARY KEY)\b", a) and pg:
        add("HIGH", "CONSTRAINT-BUILDS-INDEX", "a UNIQUE or PRIMARY KEY column builds an index while blocking writes",
            "add the column, CREATE UNIQUE INDEX CONCURRENTLY, then ADD CONSTRAINT ... USING INDEX")
    return out


# ---------------------------------------------------------------- framework rules
def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def call_spans(text: str, name_rx: str):
    """Yield (match_start, call_text) for each call to a function matching name_rx, with balanced parentheses."""
    for m in re.finditer(name_rx + r"\s*\(", text):
        i, depth, q = m.end(), 1, None
        while i < len(text) and depth:
            c = text[i]
            if q:
                if c == "\\":
                    i += 2
                    continue
                if c == q:
                    q = None
            elif c in "'\"":
                q = c
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            i += 1
        yield m.start(), text[m.start():i]


def string_literals(call: str):
    """The text of Python or Ruby string literals in a call, triple-quoted and heredocs included."""
    out = []
    for m in re.finditer(r'(?s)(?:[rRbBuUfF]{0,2})("""|\'\'\')(.*?)\1', call):
        out.append(m.group(2))
    rest = re.sub(r'(?s)("""|\'\'\').*?\1', "", call)
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'', rest):
        out.append(m.group(1) if m.group(1) is not None else m.group(2))
    return out


def py_section(text: str, start_name: str, end_name: str) -> tuple[str, int]:
    m = re.search(r"^def " + start_name + r"\b.*$", text, re.M)
    if not m:
        return "", 0
    end = re.search(r"^def " + end_name + r"\b", text[m.end():], re.M)
    body = text[m.start(): m.end() + end.start()] if end else text[m.start():]
    return body, m.start()


def alembic_rules(text, file, ctx):
    out = []
    body, off = py_section(text, "upgrade", "downgrade")
    if not body:
        return out
    autocommit = "autocommit_block" in body
    created = {s.lower() for s in re.findall(r"op\.create_table\(\s*['\"]([\w.]+)['\"]", body)}
    # the spans of `with ...autocommit_block():` bodies, where statements run outside the transaction
    ac_spans = []
    for m in re.finditer(r"^([ \t]*)with\b[^\n]*autocommit_block\(\)[^\n]*:[ \t]*$", body, re.M):
        indent = len(m.group(1).expandtabs())
        end = len(body)
        for nl in re.finditer(r"^([ \t]*)\S", body[m.end():], re.M):
            if len(nl.group(1).expandtabs()) <= indent:
                end = m.end() + nl.start()
                break
        ac_spans.append((m.end(), end))

    def in_autocommit(pos):
        return any(a <= pos < b for a, b in ac_spans)

    def add(sev, rule, pos, call, why, fix=None):
        out.append(finding(sev, rule, file, line_of(text, off + pos), call, why, fix))

    for pos, call in call_spans(body, r"op\.drop_table"):
        add("CRITICAL", "DROP-TABLE", pos, call, "drops the table and every row in it",
            "rename it first and drop it in a later release; take a backup")
    for pos, call in call_spans(body, r"op\.drop_column"):
        add("CRITICAL", "DROP-COLUMN", pos, call, "drops a column and all of its data; running code that still uses it fails",
            "stop using the column in code first, deploy, then drop it later")
    for pos, call in call_spans(body, r"op\.rename_table"):
        add("HIGH", "RENAME-BREAKS-CODE", pos, call, "renames a table that running code still queries")
    for pos, call in call_spans(body, r"op\.alter_column"):
        if "new_column_name" in call:
            add("HIGH", "RENAME-BREAKS-CODE", pos, call, "renames a column that running code still uses",
                "add the new column, write to both, backfill, switch reads, then drop the old one")
        if re.search(r"\btype_\s*=", call):
            add("HIGH", "COLUMN-TYPE-CHANGE", pos, call, "changing a column's type usually rewrites the table and blocks reads and writes",
                "add a new column, backfill in batches, switch code, then drop the old one")
        if re.search(r"\bnullable\s*=\s*False", call):
            add("HIGH", "SET-NOT-NULL-SCAN", pos, call, "SET NOT NULL scans every row under an exclusive lock and fails if any row is NULL",
                "add a CHECK (col IS NOT NULL) NOT VALID constraint, validate it separately, then set NOT NULL")
    for pos, call in call_spans(body, r"op\.add_column"):
        tbl = re.search(r"op\.add_column\(\s*['\"]([\w.]+)['\"]", call)
        if tbl and tbl.group(1).lower() in created:
            continue
        if re.search(r"nullable\s*=\s*False", call) and not re.search(r"server_default\s*=", call):
            add("HIGH", "ADD-NOT-NULL-NO-DEFAULT", pos, call, "a NOT NULL column without server_default fails on a table that already has rows",
                "add it nullable or with server_default, backfill, then make it NOT NULL")
        elif re.search(r"server_default\s*=\s*sa\.(func|text)\.?\w*\(?\s*['\"]?\s*(gen_random_uuid|uuid_generate|uuidv[47]|random|clock_timestamp|nextval)", call, re.I):
            add("HIGH", "ADD-COLUMN-VOLATILE-DEFAULT", pos, call, "a per-row default (now(), random(), a UUID) rewrites the whole table")
    for pos, call in call_spans(body, r"op\.create_index"):
        tbl = re.search(r"op\.create_index\(\s*[^,]+,\s*['\"]([\w.]+)['\"]", call)
        if tbl and tbl.group(1).lower() in created:
            continue
        if "postgresql_concurrently=True" in call.replace(" ", ""):
            if not autocommit:
                add("HIGH", "CONCURRENT-INDEX-IN-TRANSACTION", pos, call, "Alembic runs upgrade() in a transaction, where CREATE INDEX CONCURRENTLY fails",
                    "wrap it in `with op.get_context().autocommit_block():`")
        elif ctx["dialect"] == "postgres":
            add("HIGH", "INDEX-NOT-CONCURRENT", pos, call, "builds the index while blocking writes to the table",
                "pass postgresql_concurrently=True inside `with op.get_context().autocommit_block():`")
    for pos, call in call_spans(body, r"op\.drop_index"):
        if "postgresql_concurrently=True" not in call.replace(" ", "") and ctx["dialect"] == "postgres":
            add("MEDIUM", "DROP-INDEX-NOT-CONCURRENT", pos, call, "drops the index under an ACCESS EXCLUSIVE lock")
    for name, rule, why in ((r"op\.create_foreign_key", "CONSTRAINT-VALIDATION-LOCK", "adding a foreign key validates every row while blocking writes on both tables"),
                            (r"op\.create_check_constraint", "CONSTRAINT-VALIDATION-LOCK", "adding a check constraint validates every row while blocking writes"),
                            (r"op\.create_unique_constraint", "CONSTRAINT-BUILDS-INDEX", "a unique constraint builds an index while blocking reads and writes"),
                            (r"op\.create_primary_key", "CONSTRAINT-BUILDS-INDEX", "a primary key builds an index while blocking reads and writes")):
        for pos, call in call_spans(body, name):
            tbl = re.search(r"\(\s*[^,]+,\s*['\"]([\w.]+)['\"]", call)
            if tbl and tbl.group(1).lower() in created:
                continue
            add("HIGH", rule, pos, call, why, "use op.execute with NOT VALID / USING INDEX and validate in a separate step")
    for pos, call in call_spans(body, r"op\.execute"):
        sql = " ".join(string_literals(call))
        ctx["in_tx"] = not in_autocommit(pos)
        out.extend(run_sql(sql, file, line_of(text, off + pos), ctx, created))
    ctx["in_tx"] = True
    for pos, call in call_spans(body, r"op\.(bulk_insert|get_bind)"):
        add("MEDIUM", "DATA-MIGRATION", pos, call, "changes data inside the schema migration; large data changes hold locks for the whole transaction",
            "run large backfills in batches in a separate step")
    return out


def django_rules(text, file, ctx):
    out = []
    non_atomic = re.search(r"^\s*atomic\s*=\s*False", text, re.M) is not None

    def add(sev, rule, pos, call, why, fix=None):
        out.append(finding(sev, rule, file, line_of(text, pos), call, why, fix))

    created = set(re.findall(r"migrations\.CreateModel\(\s*name\s*=\s*['\"](\w+)['\"]", text))
    created_l = {c.lower() for c in created}
    ctx["in_tx"] = ctx["default_tx"] = not non_atomic and ctx["dialect"] in ("postgres", "sqlite")
    ctx["no_tx_hint"] = "set atomic = False on the Migration class"

    def model_of(call):
        m = re.search(r"model_name\s*=\s*['\"](\w+)['\"]", call)
        return m.group(1).lower() if m else ""

    for pos, call in call_spans(text, r"migrations\.DeleteModel"):
        add("CRITICAL", "DROP-TABLE", pos, call, "drops the model's table and every row in it")
    for pos, call in call_spans(text, r"migrations\.RemoveField"):
        add("CRITICAL", "DROP-COLUMN", pos, call, "drops a column and its data; running code that still uses the field fails",
            "remove the field from code first (keep the column), deploy, then drop it in a later migration")
    for pos, call in call_spans(text, r"migrations\.(RenameField|RenameModel|AlterModelTable)"):
        add("HIGH", "RENAME-BREAKS-CODE", pos, call, "renames a column or table that running instances still use until they are redeployed",
            "use db_column / db_table to keep the database name, or add-copy-switch-drop across releases")
    for pos, call in call_spans(text, r"migrations\.AlterField"):
        add("MEDIUM", "ALTER-FIELD", pos, call, "may change the column type, nullability or length, which can rewrite or scan the table under a lock"
            + ("; a changed db_column renames the column, which breaks running code" if "db_column" in call else ""),
            "check the SQL with `manage.py sqlmigrate <app> <migration>` and review it with Droplock")
    for pos, call in call_spans(text, r"migrations\.AddField"):
        if model_of(call) in created_l:
            continue
        if re.search(r"ManyToManyField\b", call):
            continue   # a join table, not a column
        if "null=True" not in call.replace(" ", "") and "default=" not in call and "db_default=" not in call:
            add("HIGH", "ADD-NOT-NULL-NO-DEFAULT", pos, call, "a non-null field without a default fails on a table that already has rows")
        if re.search(r"(?<!\w)default\s*=\s*(?:[A-Za-z_]\w*\.)*(now|today|utcnow|uuid[147]|random\w*|token_\w+|gen_\w+|generate_?\w*|make_\w+|new_\w+)\s*[,)]", call):
            add("MEDIUM", "DEFAULT-EVALUATED-ONCE", pos, call,
                "Django calls a callable default once and writes that one value into every existing row (the same UUID or timestamp everywhere; with unique=True the migration fails)",
                "add the field nullable, backfill each row in a RunPython step, then make it non-null")
        if re.search(r"(models\.ForeignKey|models\.OneToOneField)", call):
            add("HIGH", "CONSTRAINT-VALIDATION-LOCK", pos, call, "adds a foreign key and an index, locking both tables against writes",
                "add the field with db_constraint=False and db_index=False, then add the index concurrently and the constraint NOT VALID")
        if "unique=True" in call.replace(" ", "") and not re.search(r"ManyToManyField\b", call):
            add("HIGH", "CONSTRAINT-BUILDS-INDEX", pos, call, "a unique field builds an index while blocking writes")
    for pos, call in call_spans(text, r"migrations\.(AddIndex|AlterIndexTogether)"):
        if model_of(call) in created_l:
            continue
        add("HIGH", "INDEX-NOT-CONCURRENT", pos, call, "builds the index while blocking writes to the table",
            "use AddIndexConcurrently from django.contrib.postgres.operations in a migration with atomic = False")
    for pos, call in call_spans(text, r"\bAddIndexConcurrently"):
        if not non_atomic:
            add("HIGH", "CONCURRENT-INDEX-IN-TRANSACTION", pos, call, "AddIndexConcurrently fails inside a transaction", "set atomic = False on the Migration class")
    for pos, call in call_spans(text, r"migrations\.(AddConstraint|AlterUniqueTogether)"):
        if model_of(call) in created_l:
            continue
        add("HIGH", "CONSTRAINT-VALIDATION-LOCK", pos, call, "validates every existing row (and builds an index for unique constraints) while blocking writes",
            "add the index concurrently first, or the constraint NOT VALID via RunSQL, then validate separately")
    for pos, call in call_spans(text, r"migrations\.RemoveIndex"):
        add("MEDIUM", "DROP-INDEX-NOT-CONCURRENT", pos, call, "drops the index under a lock; use RemoveIndexConcurrently")
    for pos, call in call_spans(text, r"migrations\.RunPython"):
        add("MEDIUM", "DATA-MIGRATION", pos, call, "runs Python code against the data inside the migration transaction",
            "make it batch over large tables, and give it a reverse function")
    for pos, call in call_spans(text, r"migrations\.RunSQL"):
        lits = string_literals(call)
        sql = lits[0] if lits else ""
        out.extend(run_sql(sql, file, line_of(text, pos), ctx, set()))
    return out


def rails_rules(text, file, ctx):
    out = []
    m = re.search(r"^\s*def (change|up)\b", text, re.M)
    if not m:
        return out
    end = re.search(r"^\s*def down\b", text[m.end():], re.M)
    body_end = m.end() + end.start() if end else len(text)
    body = text[m.start():body_end]
    off = m.start()
    no_tx = "disable_ddl_transaction!" in text
    ctx["in_tx"] = ctx["default_tx"] = not no_tx and ctx["dialect"] in ("postgres", "sqlite")
    ctx["no_tx_hint"] = "add `disable_ddl_transaction!` to the migration class"
    created = set(re.findall(r"create_table\s*\(?\s*[:'\"](\w+)", body))

    def add(sev, rule, pos, stmt, why, fix=None):
        out.append(finding(sev, rule, file, line_of(text, off + pos), stmt, why, fix))

    for mm in re.finditer(r"^[ \t]*(\w+[!?]?)\b(.*)$", body, re.M):
        verb, args = mm.group(1), mm.group(2)
        stmt = (verb + args).strip()
        tbl = re.match(r"\s*\(?\s*[:'\"](\w+)", args)
        on_new = bool(tbl and tbl.group(1) in created)
        pos = mm.start()
        if verb == "drop_table":
            add("CRITICAL", "DROP-TABLE", pos, stmt, "drops the table and every row in it")
        elif verb in ("remove_column", "remove_columns", "remove_reference", "remove_belongs_to", "remove_timestamps"):
            add("CRITICAL", "DROP-COLUMN", pos, stmt, "drops columns and their data; running code that still uses them fails",
                "add the columns to self.ignored_columns and deploy first, then remove them in a later migration")
        elif verb in ("rename_column", "rename_table"):
            add("HIGH", "RENAME-BREAKS-CODE", pos, stmt, "renames a column or table that running instances still use",
                "add the new column, write to both, backfill, switch reads, then remove the old one")
        elif verb == "change_column":
            add("HIGH", "COLUMN-TYPE-CHANGE", pos, stmt, "changing a column's type rewrites the table and blocks reads and writes",
                "add a new column, backfill in batches, switch code, then remove the old one")
        elif verb == "change_column_null" and re.search(r",\s*false\b", args):
            add("HIGH", "SET-NOT-NULL-SCAN", pos, stmt, "SET NOT NULL scans every row under an exclusive lock",
                "add_check_constraint ... validate: false, validate_check_constraint, then change_column_null")
        elif verb == "add_column" and not on_new:
            if re.search(r"null:\s*false", args) and "default:" not in args:
                add("HIGH", "ADD-NOT-NULL-NO-DEFAULT", pos, stmt, "a NOT NULL column without a default fails on a table that already has rows")
            elif re.search(r"default:\s*->", args) and VOLATILE.search(args):
                add("HIGH", "ADD-COLUMN-VOLATILE-DEFAULT", pos, stmt, "a default computed per row (random(), a UUID) rewrites the whole table",
                    "add the column without a default, backfill in batches, then set the default")
        elif verb in ("add_index",) and not on_new:
            if "algorithm: :concurrently" not in args:
                add("HIGH", "INDEX-NOT-CONCURRENT", pos, stmt, "builds the index while blocking writes to the table",
                    "add `algorithm: :concurrently` and `disable_ddl_transaction!`")
            elif not no_tx:
                add("HIGH", "CONCURRENT-INDEX-IN-TRANSACTION", pos, stmt, "a concurrent index cannot be built inside the migration transaction",
                    "add `disable_ddl_transaction!` to the migration class")
        elif verb == "remove_index" and "algorithm: :concurrently" not in args:
            add("MEDIUM", "DROP-INDEX-NOT-CONCURRENT", pos, stmt, "drops the index under an exclusive lock")
        elif verb in ("add_reference", "add_belongs_to") and not on_new:
            if "index: false" not in args and "algorithm: :concurrently" not in args:
                add("HIGH", "INDEX-NOT-CONCURRENT", pos, stmt, "add_reference also builds an index, blocking writes",
                    "pass index: {algorithm: :concurrently} with disable_ddl_transaction!")
            if re.search(r"foreign_key:\s*(true|\{)", args) and "validate: false" not in args:
                add("HIGH", "CONSTRAINT-VALIDATION-LOCK", pos, stmt, "the foreign key locks both tables against writes while it is validated",
                    "add_foreign_key ... validate: false, then validate_foreign_key in a later migration")
        elif verb in ("add_foreign_key", "add_check_constraint") and not on_new and "validate: false" not in args:
            add("HIGH", "CONSTRAINT-VALIDATION-LOCK", pos, stmt, "validates every row while blocking writes",
                "pass validate: false, then validate in a separate migration")
        elif verb in ("execute", "safety_assured"):
            sql = " ".join(string_literals(args))
            hd = re.match(r"\s*\(?\s*<<[~-]?['\"]?(\w+)['\"]?", args)
            if hd:
                rest = body[mm.end():]
                term = re.search(r"^\s*" + hd.group(1) + r"\s*$", rest, re.M)
                sql = rest[: term.start()] if term else rest
            out.extend(run_sql(sql, file, line_of(text, off + pos), ctx, set(created)))
    # index builds inside `change_table` blocks (not create_table, whose table is new)
    for blk in re.finditer(r"^([ \t]*)change_table\b[^\n]*\bdo\b[^\n]*$", body, re.M):
        indent = len(blk.group(1).expandtabs())
        end = re.search(r"^[ \t]{0,%d}end\b" % indent, body[blk.end():], re.M)
        inner = body[blk.end(): blk.end() + end.start()] if end else body[blk.end():]
        for tm in re.finditer(r"^[ \t]*t\.(index|references|belongs_to)\b(.*)$", inner, re.M):
            targs = tm.group(2)
            if tm.group(1) == "index" and "algorithm: :concurrently" not in targs or \
                    tm.group(1) != "index" and "index: false" not in targs and "algorithm: :concurrently" not in targs:
                add("HIGH", "INDEX-NOT-CONCURRENT", blk.end() + tm.start(), tm.group(0).strip(),
                    "builds an index while blocking writes to the table",
                    "use add_index ... algorithm: :concurrently with disable_ddl_transaction!")
    for mm in re.finditer(r"^\s*t\.(remove|rename|change|remove_references|remove_index|remove_timestamps)\b(.*)$", body, re.M):
        verb = mm.group(1)
        sev, rule, why = {
            "remove": ("CRITICAL", "DROP-COLUMN", "drops columns and their data"),
            "remove_references": ("CRITICAL", "DROP-COLUMN", "drops reference columns and their data"),
            "remove_timestamps": ("CRITICAL", "DROP-COLUMN", "drops the timestamp columns"),
            "rename": ("HIGH", "RENAME-BREAKS-CODE", "renames a column that running code still uses"),
            "change": ("HIGH", "COLUMN-TYPE-CHANGE", "changes a column's type, rewriting the table"),
            "remove_index": ("MEDIUM", "DROP-INDEX-NOT-CONCURRENT", "drops an index under a lock"),
        }[verb]
        add(sev, rule, mm.start(), mm.group(0).strip(), why)
    return out


def run_sql(sql: str, file: str, line: int, ctx: dict, created: set):
    out = []
    sub = dict(ctx)
    sub["created"] = set(ctx["created"]) | {c.lower() for c in created}
    for stmt, ln in split_sql(sql):
        out.extend(sql_rules(stmt, file, line + ln - 1, sub))
    ctx["locking"] = ctx["locking"] or sub["locking"]
    ctx["lock_timeout"] = ctx["lock_timeout"] or sub["lock_timeout"]
    return out


# ---------------------------------------------------------------- files
def detect_dialect(texts) -> str:
    joined = "\n".join(texts)[:2_000_000]
    if re.search(r"`\w+`|\bENGINE\s*=|\bAUTO_INCREMENT\b|\bMODIFY\s+COLUMN\b|ALGORITHM\s*=\s*(INPLACE|INSTANT|COPY)", joined, re.I):
        return "mysql"
    if re.search(r"\bAUTOINCREMENT\b|\bPRAGMA\b", joined, re.I):
        return "sqlite"
    return "postgres"


def kind_of(path: str, text: str) -> str:
    low = path.lower()
    if low.endswith(".sql"):
        return "sql"
    if low.endswith(".py"):
        if "migrations.Migration" in text:
            return "django"
        if re.search(r"from alembic import|import alembic|\bop\.\w+\(", text):
            return "alembic"
        return ""
    if low.endswith(".rb") and "ActiveRecord::Migration" in text:
        return "rails"
    return ""


FLYWAY_FILE = re.compile(r"(^|/)V\d+([._]\d+)*__[^/]*\.sql$", re.I)


def is_down_file(path: str) -> bool:
    b = os.path.basename(path).lower()
    return b.endswith(".down.sql") or b.startswith("u") and re.match(r"^u\d+([._]\d+)*__", b) is not None \
        or b.endswith("_down.sql") or b == "down.sql"


def liquibase_changesets(text: str):
    """For Liquibase formatted SQL: (body, first line, runs in a transaction) for each changeset."""
    heads = list(re.finditer(r"^--\s*changeset\s+(.*)$", text, re.M | re.I))
    for k, m in enumerate(heads):
        end = heads[k + 1].start() if k + 1 < len(heads) else len(text)
        no_tx = re.search(r"runInTransaction\s*:\s*false", m.group(1), re.I) is not None
        yield text[m.end():end], text.count("\n", 0, m.end()) + 1, not no_tx


def collect(paths):
    files = []
    for p in paths:
        if os.path.isdir(p):
            for dp, dns, fns in os.walk(p):
                dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
                for fn in sorted(fns):
                    if fn.lower().endswith((".sql", ".py", ".rb")) and fn != "__init__.py":
                        files.append(os.path.join(dp, fn))
        elif os.path.isfile(p):
            files.append(p)
        else:
            raise FileNotFoundError(p)
    return files


def analyze(paths, dialect="auto"):
    files = collect(paths)
    texts = {}
    for f in files:
        with open(f, encoding="utf-8", errors="replace") as fh:
            texts[f] = fh.read()
    if dialect == "auto":
        dialect = detect_dialect([t for f, t in texts.items() if f.lower().endswith(".sql")] or list(texts.values()))
    findings, reviewed, skipped = [], [], []
    for f in files:
        text = texts[f]
        kind = kind_of(f, text)
        shown = f.replace("\\", "/")
        while shown.startswith("./"):
            shown = shown[2:]
        if not kind or is_down_file(f):
            skipped.append(shown)
            continue
        reviewed.append(shown)
        ctx = {"dialect": dialect, "in_tx": False, "default_tx": False, "created": set(), "locking": False,
               "lock_timeout": False, "no_tx_hint": "run it in a migration that is not wrapped in a transaction"}
        if kind == "sql":
            pg = dialect == "postgres"
            bs = dialect == "mysql"
            sec = up_section(text)
            chunks = None
            if sec:
                body, base, tx = sec
                ctx["in_tx"] = ctx["default_tx"] = tx
                ctx["no_tx_hint"] = "mark the migration `-- +goose NO TRANSACTION` or `-- migrate:up transaction:false`"
            elif re.match(r"\s*--\s*liquibase\s+formatted\s+sql", text, re.I):
                chunks = list(liquibase_changesets(text))
                ctx["no_tx_hint"] = "put it in its own changeset with runInTransaction:false"
            else:
                body, base = text, 1
                stmts = [st for st, _ in split_sql(body, base, bs)]
                non_tx = [st for st in stmts if NON_TX.match(re.sub(r"\s+", " ", strip_strings(st, bs).upper()).strip())]
                if pg and FLYWAY_FILE.search(shown):
                    # Flyway runs a migration made only of statements that cannot run in a transaction
                    # (CONCURRENTLY, VACUUM) outside one, and refuses one that mixes them with others
                    ctx["in_tx"] = ctx["default_tx"] = len(non_tx) < len(stmts)
                    ctx["no_tx_hint"] = ("Flyway refuses a migration that mixes this with other statements unless mixed=true; "
                                         "put it in a migration of its own")
                elif pg and ("/prisma/migrations/" in "/" + shown or shown.lower().endswith(".up.sql")):
                    # Prisma and golang-migrate send the file as one batch, which PostgreSQL runs as one transaction
                    ctx["in_tx"] = ctx["default_tx"] = len(stmts) > 1
                    ctx["no_tx_hint"] = "put the statement alone in a migration of its own"
            for b_text, b_line, b_tx in (chunks if chunks is not None else [(body, base, None)]):
                if b_tx is not None:
                    ctx["in_tx"] = ctx["default_tx"] = b_tx and pg
                for stmt, ln in split_sql(b_text, b_line, bs):
                    findings.extend(sql_rules(stmt, shown, ln, ctx))
        elif kind == "alembic":
            ctx["in_tx"] = True
            findings.extend(alembic_rules(text, shown, ctx))
        elif kind == "django":
            findings.extend(django_rules(text, shown, ctx))
        elif kind == "rails":
            findings.extend(rails_rules(text, shown, ctx))
        if ctx["locking"] and not ctx["lock_timeout"] and dialect in ("postgres", "mysql") and kind == "sql" \
                and any(x["file"] == shown and x["severity"] in ("HIGH", "CRITICAL") for x in findings):
            findings.append(finding("MEDIUM", "LOCK-TIMEOUT-MISSING", shown, 1, "(whole file)",
                                    "a statement waiting for its lock blocks every query queued behind it; without a lock timeout that can stall the application",
                                    "start the migration with SET lock_timeout = '5s' (and retry on timeout)" if dialect == "postgres" else
                                    "start the migration with SET SESSION lock_wait_timeout = 5 (and retry on timeout)"))
    findings.sort(key=lambda x: (SEV_RANK[x["severity"]], x["file"], x["line"]))
    return {"dialect": dialect, "files_reviewed": reviewed, "files_skipped": skipped, "findings": findings}


def verdict(findings) -> str:
    sevs = {f["severity"] for f in findings}
    if "CRITICAL" in sevs:
        return "BLOCK"
    if "HIGH" in sevs:
        return "WARN"
    if "MEDIUM" in sevs:
        return "REVIEW"
    return "OK"


# ---------------------------------------------------------------- review marker
def alembic_globs(root: str):
    ini = os.path.join(root, "alembic.ini")
    out = []
    if os.path.isfile(ini):
        with open(ini, encoding="utf-8", errors="replace") as fh:
            m = re.search(r"^\s*script_location\s*=\s*(\S+)", fh.read(), re.M)
        if m:
            loc = m.group(1).replace("%(here)s/", "").replace("%(here)s", "").strip("/") or "."
            out.append(f"{loc}/versions/*.py")
    return out


def expand(root: str, patterns):
    """The files matched by the patterns, in the order the gate computes them: pattern by pattern,
    each pattern's matches sorted by their byte values, duplicates dropped."""
    seen, out = set(), []
    for pat in patterns:
        matches = [os.path.relpath(p, root).replace("\\", "/") for p in globmod.glob(os.path.join(root, pat))
                   if os.path.isfile(p)]
        for rel in sorted(matches, key=lambda s: s.encode("utf-8")):
            if rel not in seen:
                seen.add(rel)
                out.append(rel)
    return out


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_marker(root: str, patterns, result, approved=False, reason=""):
    root = os.path.abspath(root)
    if not patterns:
        patterns = [g for g in alembic_globs(root) + DISCOVERY_GLOBS if expand(root, [g])]
    for g in patterns:
        if any(c in g for c in "\n\r\"'\\$`") or g.startswith("/") or ".." in g.split("/"):
            raise ValueError(f"unsupported glob pattern: {g!r} (use a relative pattern with / separators)")
    files = expand(root, patterns)
    if not files:
        raise ValueError("no migration files found under the project root; pass --glob with the pattern of your migration files")
    for rel in files:
        if any(c in rel for c in "\n\r"):
            raise ValueError(f"file name with a line break is not supported: {rel!r}")
    d = os.path.join(root, ".droplock")
    os.makedirs(d, exist_ok=True)
    gi = os.path.join(d, ".gitignore")
    if not os.path.exists(gi):
        with open(gi, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("*\n")
    lines = ["droplock-review 1", f"verdict {verdict(result['findings'])}", f"approved {'yes' if approved else 'no'}",
             f"reviewed {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"]
    if reason:
        lines.append("reason " + re.sub(r"[\r\n]+", " ", reason)[:500])
    counts = {s: sum(1 for f in result["findings"] if f["severity"] == s) for s in SEV}
    lines.append("counts " + " ".join(f"{k.lower()}={v}" for k, v in counts.items()))
    lines += [f"glob {g}" for g in patterns]
    lines += [f"file {sha256(os.path.join(root, rel))} {rel}" for rel in files]
    tmp = os.path.join(d, "review.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, os.path.join(d, "review"))
    return os.path.join(d, "review"), files


# ---------------------------------------------------------------- output
def render_text(result) -> str:
    fs = result["findings"]
    v = verdict(fs)
    counts = {s: sum(1 for f in fs if f["severity"] == s) for s in SEV}
    out = [f"Droplock: {v}  ({counts['CRITICAL']} critical, {counts['HIGH']} high, {counts['MEDIUM']} medium, {counts['LOW']} low)",
           f"Reviewed {len(result['files_reviewed'])} migration file(s) as {result['dialect']}"
           + (f"; skipped {len(result['files_skipped'])} (down migrations or not migrations)" if result["files_skipped"] else ""), ""]
    for f in fs:
        out.append(f"{f['severity']:<8} [{f['rule']}] {f['file']}:{f['line']}")
        out.append(f"         {f['statement']}")
        out.append(f"         why: {f['why']}")
        if f.get("fix"):
            out.append(f"         fix: {f['fix']}")
        out.append("")
    if not fs:
        out.append("No findings. OK means the rules found nothing; it does not prove the migration is correct.")
    return "\n".join(out).rstrip() + "\n"


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="Review database migrations before they run.")
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--dialect", choices=("auto", "postgres", "mysql", "sqlite"), default="auto")
    ap.add_argument("--format", choices=("text", "json"), default="text")
    ap.add_argument("--exit-code", action="store_true")
    ap.add_argument("--record", metavar="ROOT", help="write ROOT/.droplock/review for the migrate gate")
    ap.add_argument("--glob", action="append", default=[], help="migration file pattern relative to ROOT (repeatable)")
    a = ap.parse_args(argv)
    try:
        result = analyze(a.paths, a.dialect)
    except (OSError, UnicodeError) as exc:
        print(f"droplock: cannot read {exc}", file=sys.stderr)
        return 3
    if not result["files_reviewed"]:
        print("droplock: no migration files found in the given paths (SQL, Alembic, Django or Rails)", file=sys.stderr)
        return 3
    marker = None
    if a.record:
        try:
            marker, files = write_marker(a.record, a.glob, result)
        except (ValueError, OSError) as exc:
            print(f"droplock: could not record the review: {exc}", file=sys.stderr)
            return 3
        result["marker"] = {"path": marker.replace("\\", "/"), "files_fingerprinted": len(files)}
    result["verdict"] = verdict(result["findings"])
    if a.format == "json":
        print(json.dumps(result, indent=2))
    else:
        text = render_text(result)
        if marker:
            text += (f"\nRecorded the review in {marker} ({len(files)} migration files fingerprinted). "
                     + ("The migrate gate will now allow these migrations."
                        if result["verdict"] != "BLOCK" else
                        "The verdict is BLOCK: the migrate gate stays closed until the user runs /droplock:approve.") + "\n")
        print(text, end="")
    if a.exit_code:
        return {"BLOCK": 2, "WARN": 1}.get(result["verdict"], 0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
