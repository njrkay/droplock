#!/bin/bash
# Scenario tests for hooks/droplock-gate.sh together with the review and approve scripts.
# Plain bash plus Python, so the same file runs on Linux, macOS (bash 3.2) and Windows (Git Bash).
# Usage: bash tests/test_hook.sh [python-command]
set -u
HERE=${0%/*}; [ "$HERE" = "$0" ] && HERE=.
ROOT_DIR="$HERE/.."
HOOK="$ROOT_DIR/hooks/droplock-gate.sh"
PY=${1:-python3}
ANALYZE="$ROOT_DIR/skills/review/scripts/analyze_migration.py"
APPROVE="$ROOT_DIR/skills/approve/scripts/approve_review.py"
TMP=${TMPDIR:-/tmp}/droplock-test.$$
P="$TMP/proj"
mkdir -p "$P/db/migrations" "$P/backend/app/migrations" "$P/sub" "$TMP/empty"
printf 'CREATE TABLE a (id int);\n' > "$P/db/migrations/001_init.sql"
printf 'ALTER TABLE a ADD COLUMN note text;\n' > "$P/db/migrations/002_note.sql"
pass=0; fail=0

json_escape() {
  local s=$1 bs='\' q='"'
  s=${s//"$bs"/"$bs$bs"}
  s=${s//"$q"/"$bs$q"}
  s=${s//"
"/"${bs}n"}
  R=$s
}

run() {
  local cmd cwd
  json_escape "$1"; cmd=$R
  json_escape "$2"; cwd=$R
  printf '{"tool_name":"Bash","cwd":"%s","tool_input":{"command":"%s"}}' "$cwd" "$cmd" > "$TMP/in.json"
  bash "$HOOK" < "$TMP/in.json" > "$TMP/out" 2> "$TMP/err"; RC=$?
  OUT=""; ERR=""
  IFS= read -r -d '' OUT < "$TMP/out" || true
  IFS= read -r -d '' ERR < "$TMP/err" || true
}

expect() {
  local want=$1 cmd=$2 cwd=${3:-$P} label=${4:-} got
  run "$cmd" "$cwd"
  if [ -n "$OUT" ]; then got=stdout-output
  elif [ "$RC" -eq 2 ] && [ -n "$ERR" ]; then got=deny
  elif [ "$RC" -eq 0 ] && [ -z "$ERR" ]; then got=allow
  else got="exit-$RC"
  fi
  if [ "$got" = "$want" ]; then pass=$((pass+1))
  else fail=$((fail+1)); printf 'FAIL  %s want %s got %s: %s\n        %s\n' "$label" "$want" "$got" "$cmd" "$ERR"
  fi
}

case "$ANALYZE" in /*) ;; *) ANALYZE="$(cd "$ROOT_DIR" && pwd)/skills/review/scripts/analyze_migration.py"; APPROVE="$(cd "$ROOT_DIR" && pwd)/skills/approve/scripts/approve_review.py" ;; esac

review() {
  # $1 = project dir: review every migration in it and record the review there
  (cd "$1" && "$PY" "$ANALYZE" . --record . > "$TMP/review.out" 2>&1)
}

# ---- unrelated commands are never touched
expect allow 'ls -la'
expect allow 'git status'
expect allow 'echo "remember to migrate later"'
expect allow 'alembic history'
expect allow 'alembic revision --autogenerate -m "x"'
expect allow 'python manage.py makemigrations'
expect allow 'python manage.py showmigrations'
expect allow 'rails console'
expect allow 'bin/rails db:migrate:status'
expect allow 'prisma generate'
expect allow 'goose status'
expect allow 'flyway info'
expect allow 'grep -r "db:migrate" docs'

# ---- not reviewed yet
expect deny 'alembic upgrade head'
expect deny 'python manage.py migrate'
expect deny 'bundle exec rails db:migrate'
expect deny 'bin/rails db:migrate'
expect deny 'poetry run alembic upgrade head'
expect deny 'yarn prisma migrate deploy'
expect deny 'flyway -url=jdbc:postgresql://db/app migrate'
expect deny 'migrate -path db/migrations -database "$DATABASE_URL" up'
expect deny 'goose -dir db/migrations postgres "$DSN" up'
expect deny 'dbmate up'
expect deny 'knex migrate:latest'
expect deny 'sqlx migrate run'
expect deny 'diesel migration run'
expect deny 'atlas migrate apply --env prod'
expect deny 'liquibase update'
expect deny 'cd sub && alembic upgrade head'
expect deny 'bash -c "python manage.py migrate --noinput"'
expect deny 'DATABASE_URL=postgres://x alembic upgrade head'

# ---- always the user's decision, reviewed or not
expect deny 'rails db:drop'
expect deny 'bin/rails db:reset'
expect deny 'rake db:schema:load'
expect deny 'rails db:rollback STEP=2'
expect deny 'prisma migrate reset --force'
expect deny 'prisma db push --accept-data-loss'
expect deny 'python manage.py flush --noinput'
expect deny 'python manage.py migrate shop zero'
expect deny 'alembic downgrade -1'
expect deny 'flyway clean'
expect deny 'migrate -path db/migrations -database x drop -f'
expect deny 'migrate -path db/migrations -database x down 1'
expect deny 'goose postgres x reset'
expect deny 'dbmate drop'
expect deny 'sequelize db:migrate:undo:all'
expect deny 'typeorm schema:drop'
expect deny 'liquibase drop-all'
expect deny 'atlas schema apply --auto-approve'
expect deny 'bin/rails db:setup'
expect deny 'rails db:migrate:reset'
expect deny 'rails db:migrate VERSION=0'
expect deny 'VERSION=20200101000000 bin/rails db:migrate'
expect deny 'python manage.py migrate shop 0001_initial'
expect deny 'flyway -cleanOnValidationError=true migrate'
expect deny 'liquibase update-testing-rollback'
expect deny 'migrate -path db/migrations -database x goto 3'
expect deny 'atlas migrate down --env prod'

# ---- ways of starting a migrate command that the gate must still see
HDOP='<''<'
expect deny 'python -m django migrate'
expect deny 'diesel setup'
expect deny 'sqlx database setup'
expect deny 'env -S "alembic upgrade head"'
expect deny 'docker compose exec web sh -c "python manage.py migrate"'
expect deny 'kubectl exec -it api -- bash -lc "cd /app && alembic upgrade head"'
expect deny 'echo "alembic upgrade head" | bash'
expect deny "bash $HDOP< 'alembic upgrade head'"
expect deny "bash -s $HDOP'EOF'
cd app
alembic upgrade head
EOF"
expect deny "ssh deploy@db $HDOP-EOF
	rails db:drop
	EOF"
expect deny "al\$'e'mbic upgrade head"
expect allow "cat > notes.md $HDOP'EOF'
remember: alembic upgrade head
EOF
git status"
expect allow 'python manage.py sqlmigrate shop 0002'

# ---- reviewed: OK verdict lets the same files through
review "$P"
expect allow 'alembic upgrade head' "$P" 'reviewed OK'
expect allow 'python manage.py migrate' "$P"
expect allow 'cd sub && alembic upgrade head'
expect allow 'alembic upgrade head' "$P/sub" 'marker found upwards'
expect allow 'migrate -path db/migrations -database "$DATABASE_URL" up'
expect deny  'rails db:drop' "$P" 'never even when reviewed'
expect allow 'python manage.py migrate shop --noinput' "$P" 'one app, no target'
expect allow 'bin/rails db:migrate:up VERSION=20261219000000' "$P" 'a single up migration'
expect allow "bash -s $HDOP'EOF'
alembic upgrade head
EOF" "$P" 'reviewed, through a here-document'
expect deny  'python manage.py migrate shop 0001_initial' "$P" 'named target even when reviewed'
expect deny  'alembic upgrade head' "$TMP/empty" 'other project'

# ---- a changed, added or removed file closes the gate again
printf 'ALTER TABLE a ADD COLUMN note2 text;\n' >> "$P/db/migrations/002_note.sql"
expect deny 'alembic upgrade head' "$P" 'edited file'
review "$P"
expect allow 'alembic upgrade head' "$P" 'reviewed again'
printf 'ALTER TABLE a ADD COLUMN x int;\n' > "$P/db/migrations/003_x.sql"
expect deny 'alembic upgrade head' "$P" 'new file'
review "$P"
expect allow 'alembic upgrade head' "$P"
mv "$P/db/migrations/003_x.sql" "$P/db/migrations/003_y.sql"
expect deny 'alembic upgrade head' "$P" 'renamed file'
review "$P"
expect allow 'alembic upgrade head' "$P"

# ---- BLOCK needs the user's approval, and the approval holds only for those files
printf 'ALTER TABLE a DROP COLUMN note;\n' > "$P/db/migrations/004_drop.sql"
review "$P"
expect deny 'alembic upgrade head' "$P" 'BLOCK not approved'
"$PY" "$APPROVE" --root "$P" --reason "the column is unused, backup taken" > /dev/null 2>&1
expect allow 'alembic upgrade head' "$P" 'BLOCK approved'
printf -- '-- comment\n' >> "$P/db/migrations/004_drop.sql"
expect deny 'alembic upgrade head' "$P" 'approved then edited'
if "$PY" "$APPROVE" --root "$P" --reason "again" > /dev/null 2>&1; then
  fail=$((fail+1)); echo "FAIL  approve accepted changed files"
else pass=$((pass+1)); fi
review "$P"
"$PY" "$APPROVE" --root "$P" --reason "ok" > /dev/null 2>&1
expect allow 'alembic upgrade head' "$P"
"$PY" "$APPROVE" --root "$P" --revoke > /dev/null 2>&1
expect deny 'alembic upgrade head' "$P" 'revoked'

# ---- a project in a subdirectory, named by its manage.py
B="$P/backend"
printf 'from django.db import migrations\n\nclass Migration(migrations.Migration):\n    operations = []\n' > "$B/app/migrations/0001_initial.py"
review "$B"
expect allow 'python backend/manage.py migrate' "$P" 'manage.py in a subdirectory'
expect allow 'python manage.py migrate' "$B"

# ---- Windows-style working directory
WINP=$(cd "$B" && pwd -W 2>/dev/null) || WINP=""
if [ -n "$WINP" ]; then
  expect allow 'python manage.py migrate' "$WINP" 'windows path'
fi

# ---- option and output contract
CLAUDE_PLUGIN_OPTION_MIGRATE_GATE=false; export CLAUDE_PLUGIN_OPTION_MIGRATE_GATE
expect allow 'rails db:drop' "$P" 'gate off'
unset CLAUDE_PLUGIN_OPTION_MIGRATE_GATE
run 'alembic upgrade head' "$TMP/empty"
if [ "$RC" -eq 2 ] && [ -z "$OUT" ]; then
  case "$ERR" in droplock:*) pass=$((pass+1)) ;; *) fail=$((fail+1)); echo "FAIL  block message: $ERR" ;; esac
else fail=$((fail+1)); echo "FAIL  block contract rc=$RC out=$OUT"; fi

rm -rf "$TMP"
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
