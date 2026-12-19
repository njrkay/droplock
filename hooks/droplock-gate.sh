#!/bin/bash
# Droplock migrate gate: PreToolUse hook for the Bash tool.
#
# Lets a database migration command run only when the project's migration files are exactly the
# ones /droplock:review last reviewed (and, if that review ended in BLOCK, the user accepted it
# with /droplock:approve). Commands that destroy a database outright (dropping or resetting it,
# rolling migrations back) are always left to the user.
#
# What it reads: the hook's JSON on stdin (tool_input.command and cwd), the review record
# `.droplock/review` in the project, and the migration files that record lists (to hash them).
# What it writes: nothing on standard output; a block is a message on standard error and exit
# status 2. It runs nothing except a hash tool (sha256sum or shasum) on the migration files,
# changes no files and makes no network requests.
#
# Design rules:
#   * Deny-only. The hook never approves a command; when it has no objection it exits 0 silently
#     and Claude Code's normal permission flow decides.
#   * Fail closed on its own errors when the command looks like a migration.
#   * Plain shell, compatible with the macOS system shell (3.2) and Git Bash on Windows. The
#     command line is split into words by the functions below; nothing in it is executed.
#
# Turn it off with the plugin's `migrate_gate` option.

set -u
LC_ALL=C

TAB='	'
NL='
'
BACKSLASH='\'
DQ_CLASS='["\\]'
QUOTE_CLASS='["'"'"'\\$]'
HD='<''<'
MAX_LEN=65536
ENABLED="${CLAUDE_PLUGIN_OPTION_MIGRATE_GATE:-${CLAUDE_PLUGIN_OPTION_migrate_gate:-true}}"
REVIEW_SKILL=/droplock:review
APPROVE_SKILL=/droplock:approve
TAIL="If the user wants this anyway, they can run it themselves in their own terminal, or turn the gate off with the plugin's migrate_gate option."

# ---------------------------------------------------------------- output
deny() {
  # $1 = reason; @NL@ marks a line break. Reason to standard error, exit 2: the standard block.
  local msg=$1
  msg=${msg//[[:cntrl:]]/}
  msg=${msg//@NL@/$NL}
  echo "$msg" >&2
  exit 2
}
no_objection() { exit 0; }

# ---------------------------------------------------------------- reading the hook input
json_string() {
  # $1 = field name. R = the decoded string value of the first `"name": "..."` pair in INPUT,
  # or empty. Scanned in 1 KiB windows so the cost stays linear on long input.
  local s name="\"$1\"" pre c win acc i n esc
  local -a parts
  R=""
  case "$INPUT" in *"$name"*) ;; *) return 0 ;; esac
  s=${INPUT#*"$name"}
  pre=${s%%[![:space:]]*}; s=${s:${#pre}}
  [ "${s:0:1}" = ":" ] || return 0
  s=${s:1}
  pre=${s%%[![:space:]]*}; s=${s:${#pre}}
  [ "${s:0:1}" = '"' ] || return 0
  s=${s:1}
  n=${#s}; i=0; esc=0; parts=()
  while [ "$i" -lt "$n" ]; do
    win=${s:i:1024}; i=$((i+${#win}))
    acc=""
    while [ -n "$win" ]; do
      if [ "$esc" -eq 0 ]; then
        pre=${win%%$DQ_CLASS*}
        acc="$acc$pre"
        win=${win:${#pre}}
        [ -z "$win" ] && break
        c=${win:0:1}; win=${win:1}
        if [ "$c" = '"' ]; then i=$n; break; fi
        esc=1
        [ -z "$win" ] && break
      fi
      c=${win:0:1}; win=${win:1}; esc=0
      case "$c" in
        n) acc="$acc$NL" ;;
        t) acc="$acc$TAB" ;;
        r|b|f) ;;
        u) acc="$acc${BACKSLASH}u" ;;
        *) acc="$acc$c" ;;
      esac
    done
    parts+=("$acc")
  done
  if [ "${#parts[@]}" -gt 0 ]; then local IFS=''; R="${parts[*]}"; fi
}

dequote() {
  # R = $1 with every quote, backslash and dollar sign removed (a quick pre-filter only)
  local s="$1" pre win acc i=0 n=${#1}
  local -a parts
  R=""; parts=()
  while [ "$i" -lt "$n" ]; do
    win=${s:i:1024}; i=$((i+${#win}))
    acc=""
    while [ -n "$win" ]; do
      pre=${win%%$QUOTE_CLASS*}
      acc="$acc$pre"
      win=${win:${#pre}}
      [ -z "$win" ] && break
      win=${win:1}
    done
    parts+=("$acc")
  done
  if [ "${#parts[@]}" -gt 0 ]; then local IFS=''; R="${parts[*]}"; fi
}

# ---------------------------------------------------------------- splitting a command line
tokenize() {
  # Split $1 into shell words without expanding anything: TOKENS=(...). Quotes and backslash
  # escapes are removed. Command separators (; & || ( ) newline backtick and the opener of a
  # command substitution) become the token @SEP@, a pipe becomes @PIPE@; a redirection operator
  # becomes @REDIR@ and the word after it is its target. A here-string operator becomes @HSTR@
  # followed by its word; a here-document operator becomes @HDOC@, and the document's text goes
  # to HDBODIES (in order) so that a shell reading it can be checked. Comments are skipped.
  local s=$1 n=${#1} i=0 j m win c c2 state=N w="" inw=0 hdword=0 hdpend="" hdpdash=0
  local hddelim="" hddash=0 hdline="" hdbody=""
  TOKENS=(); HDBODIES=()
  while [ "$i" -lt "$n" ]; do
    win=${s:i:512}; m=${#win}; j=0
    while [ "$j" -lt "$m" ]; do
      c=${win:j:1}; j=$((j+1))
      if [ "$j" -lt "$m" ]; then c2=${win:j:1}; else c2=${s:$((i+j)):1}; fi
      case "$state" in
        H)
          if [ "$c" = "$NL" ]; then
            if [ "$hddash" -eq 1 ]; then hdline=${hdline#"${hdline%%[!$TAB]*}"}; fi
            if [ "$hdline" = "$hddelim" ]; then
              state=N; HDBODIES+=("$hdbody"); hdbody=""
            else
              hdbody="$hdbody$hdline$NL"
            fi
            hdline=""
          else
            hdline="$hdline$c"
          fi
          continue ;;
        C)
          [ "$c" = "$NL" ] || continue
          state=N ;;
        S)
          if [ "$c" = "'" ]; then state=N; else w="$w$c"; fi
          continue ;;
        D)
          if [ "$c" = '"' ]; then state=N
          elif [ "$c" = "$BACKSLASH" ]; then
            case "$c2" in
              '"'|'$'|'`') w="$w$c2"; j=$((j+1)) ;;
              "$BACKSLASH") w="$w$c2"; j=$((j+1)) ;;
              "$NL") j=$((j+1)) ;;
              *) w="$w$c" ;;
            esac
          else w="$w$c"
          fi
          continue ;;
      esac
      # state N
      case "$c" in
        ' '|"$TAB")
          endword ;;
        "$NL")
          endword; TOKENS+=("@SEP@")
          if [ -n "$hdpend" ]; then state=H; hddelim=$hdpend; hddash=$hdpdash; hdpend=""; hdline=""; fi ;;
        ';'|'('|')'|'`')
          endword; TOKENS+=("@SEP@") ;;
        '|')
          endword
          if [ "$c2" = '|' ]; then TOKENS+=("@SEP@"); j=$((j+1))
          else
            TOKENS+=("@PIPE@")
            [ "$c2" = '&' ] && j=$((j+1))
          fi ;;
        '&')
          if [ "$c2" = '>' ]; then
            endword; TOKENS+=("@REDIR@"); j=$((j+1))
            if [ "$j" -lt "$m" ]; then c2=${win:j:1}; else c2=${s:$((i+j)):1}; fi
            [ "$c2" = '>' ] && j=$((j+1))
          else
            endword; TOKENS+=("@SEP@")
          fi ;;
        '<')
          if [ "$c2" = '<' ]; then
            j=$((j+1))
            if [ "$j" -lt "$m" ]; then c2=${win:j:1}; else c2=${s:$((i+j)):1}; fi
            if [ "$c2" = '<' ]; then
              j=$((j+1)); endword; TOKENS+=("@HSTR@")
            else
              endword; TOKENS+=("@HDOC@"); hdword=1; hdpdash=0
              if [ "$c2" = '-' ]; then hdpdash=1; j=$((j+1)); fi
            fi
          else
            case "$w" in ''|*[!0-9]*) ;; *) w=""; inw=0 ;; esac
            endword; TOKENS+=("@REDIR@")
            if [ "$c2" = '>' ] || [ "$c2" = '&' ]; then j=$((j+1)); fi
          fi ;;
        '>')
          case "$w" in ''|*[!0-9]*) ;; *) w=""; inw=0 ;; esac
          endword; TOKENS+=("@REDIR@")
          while [ "$c2" = '>' ] || [ "$c2" = '&' ] || [ "$c2" = '|' ]; do
            j=$((j+1))
            if [ "$j" -lt "$m" ]; then c2=${win:j:1}; else c2=${s:$((i+j)):1}; fi
          done ;;
        "'")
          state=S; inw=1 ;;
        '"')
          state=D; inw=1 ;;
        "$BACKSLASH")
          if [ "$c2" = "$NL" ]; then j=$((j+1))
          elif [ -n "$c2" ]; then w="$w$c2"; inw=1; j=$((j+1))
          fi ;;
        '#')
          if [ "$inw" -eq 0 ]; then state=C; else w="$w$c"; fi ;;
        '$')
          if [ "$c2" = '(' ]; then
            local c3
            if [ $((j+1)) -lt "$m" ]; then c3=${win:$((j+1)):1}; else c3=${s:$((i+j+1)):1}; fi
            if [ "$c3" = '(' ]; then w="$w$c"; inw=1
            else endword; TOKENS+=("@SEP@"); j=$((j+1))
            fi
          elif [ "$c2" = "'" ] || [ "$c2" = '"' ]; then
            inw=1   # ANSI-C or locale quoting: the quotes that follow make the word
          else
            w="$w$c"; inw=1
          fi ;;
        *)
          w="$w$c"; inw=1 ;;
      esac
    done
    i=$((i+j))
  done
  endword
  if [ "$state" = H ]; then HDBODIES+=("$hdbody$hdline"); fi   # a document cut off by the end of input
}

endword() {
  if [ "$inw" -eq 1 ]; then
    if [ "$hdword" -eq 1 ]; then hdpend=$w; hdword=0
    else TOKENS+=("$w")
    fi
  fi
  w=""; inw=0
}

# ---------------------------------------------------------------- walking simple commands
analyze_string() {
  # $1 = command text, $2 = depth. Splits it and hands each simple command to handle_simple.
  # A simple command's standard input, when the hook can see it (a here-document, a here-string,
  # or the words of the command piped into it), goes to handle_simple in STDIN_TEXT, so that a
  # shell reading its commands from standard input is checked like `bash -c`.
  local text=$1 depth=$2 t skip=0 hstr=0 hdi=0 stdin="" piped="" k
  local -a toks cmd bodies
  [ "$depth" -gt 4 ] && return 0
  tokenize "$text"
  toks=(${TOKENS[@]+"${TOKENS[@]}"})
  bodies=(${HDBODIES[@]+"${HDBODIES[@]}"})
  cmd=()
  for t in ${toks[@]+"${toks[@]}"}; do
    if [ "$skip" -eq 1 ]; then skip=0; continue; fi
    if [ "$hstr" -eq 1 ]; then hstr=0; stdin=$t; continue; fi
    case "$t" in
      @SEP@|@PIPE@)
        [ -z "$stdin" ] && stdin=$piped
        if [ "${#cmd[@]}" -gt 0 ]; then STDIN_TEXT=$stdin; handle_simple "$depth" "${cmd[@]}"; fi
        piped=""
        if [ "$t" = @PIPE@ ]; then
          k=1
          while [ "$k" -lt "${#cmd[@]}" ]; do piped="$piped${cmd[$k]}$NL"; k=$((k+1)); done
        fi
        cmd=(); stdin="" ;;
      @REDIR@) skip=1 ;;
      @HSTR@) hstr=1 ;;
      @HDOC@) stdin=${bodies[$hdi]:-}; hdi=$((hdi+1)) ;;
      *) cmd+=("$t") ;;
    esac
  done
  [ -z "$stdin" ] && stdin=$piped
  if [ "${#cmd[@]}" -gt 0 ]; then STDIN_TEXT=$stdin; handle_simple "$depth" "${cmd[@]}"; fi
  return 0
}

is_assignment() {
  local nm=${1%%=*}
  [ "$nm" = "$1" ] && return 1
  case "$nm" in ''|[0-9]*|*[!A-Za-z0-9_]*) return 1 ;; esac
  return 0
}

handle_simple() {
  local depth=$1; shift
  local base joined first stdin=$STDIN_TEXT
  STDIN_TEXT=""
  ASSIGNMENTS=""
  while [ $# -gt 0 ]; do
    base=${1##*/}; base=${base%.exe}
    case "$base" in
      '!'|'{'|'}'|then|else|elif|do|if|while|until|fi|done|time|exec|command|builtin|nohup|noglob|caffeinate|chronic|unbuffer)
        shift; continue ;;
    esac
    if is_assignment "$1"; then ASSIGNMENTS="$ASSIGNMENTS ${1%%=*}=${1#*=} "; shift; continue; fi
    case "$base" in
      sudo|doas)
        shift
        while [ $# -gt 0 ]; do
          case "$1" in
            -u|-g|-h|-p|-C|-D|-R|-T|-U) shift; [ $# -gt 0 ] && shift ;;
            --) shift; break ;;
            -*) shift ;;
            *) break ;;
          esac
        done ;;
      env)
        shift
        while [ $# -gt 0 ]; do
          case "$1" in
            -S|--split-string) shift; joined="$*"; analyze_string "$joined" $((depth+1)); return 0 ;;
            --split-string=*) joined="${1#*=}"; shift; joined="$joined $*"; analyze_string "$joined" $((depth+1)); return 0 ;;
            -u|-C|--unset|--chdir) shift; [ $# -gt 0 ] && shift ;;
            --) shift; break ;;
            -*) shift ;;
            *) if is_assignment "$1"; then ASSIGNMENTS="$ASSIGNMENTS ${1%%=*}=${1#*=} "; shift; else break; fi ;;
          esac
        done ;;
      nice|ionice|stdbuf|watch)
        shift
        while [ $# -gt 0 ]; do
          case "$1" in
            -n|-c|-p|-i|-o|-e) shift; [ $# -gt 0 ] && shift ;;
            -*) shift ;;
            *) break ;;
          esac
        done ;;
      timeout)
        shift
        while [ $# -gt 0 ]; do
          case "$1" in
            -s|-k|--signal|--kill-after) shift; [ $# -gt 0 ] && shift ;;
            -*) shift ;;
            *) shift; break ;;
          esac
        done ;;
      xargs)
        shift
        while [ $# -gt 0 ]; do
          case "$1" in
            -I|-n|-P|-L|-d|-E|-s|-a) shift; [ $# -gt 0 ] && shift ;;
            -*) shift ;;
            *) break ;;
          esac
        done ;;
      bash|sh|zsh|dash|ksh|fish|ash|busybox)
        shift
        while [ $# -gt 0 ]; do
          case "$1" in
            --*) shift ;;
            -*c*) shift; [ $# -gt 0 ] && analyze_string "$1" $((depth+1)); return 0 ;;
            -*) shift ;;
            *) return 0 ;;
          esac
        done
        # no -c and no script file: the shell reads its commands from standard input
        [ -n "$stdin" ] && analyze_string "$stdin" $((depth+1))
        return 0 ;;
      eval)
        shift; joined="$*"; analyze_string "$joined" $((depth+1)); return 0 ;;
      ssh)
        shift
        while [ $# -gt 0 ]; do
          case "$1" in
            -[bcDEeFIiJLlmOopQRSWw]) shift; [ $# -gt 0 ] && shift ;;
            -*) shift ;;
            *) shift; break ;;
          esac
        done
        joined="$*"
        if [ -n "$joined" ]; then analyze_string "$joined" $((depth+1))
        elif [ -n "$stdin" ]; then analyze_string "$stdin" $((depth+1))
        fi
        return 0 ;;
      cd|pushd)
        shift
        [ "${1:-}" = "--" ] && shift
        if [ $# -ge 1 ]; then first=$1; set_dir "$first"; fi
        return 0 ;;
      *)
        joined=$ASSIGNMENTS
        nested_shells "$depth" "$@"
        ASSIGNMENTS=$joined
        check_migrate "$@"; return 0 ;;
    esac
  done
  return 0
}

nested_shells() {
  # A shell started further along the command line with -c, as in `docker compose exec web
  # sh -c "..."` or `kubectl exec pod -- bash -lc "..."`: check its command string too.
  local depth=$1; shift
  local base
  while [ $# -gt 1 ]; do
    base=${1##*/}; base=${base%.exe}; shift
    case "$base" in
      bash|sh|zsh|dash|ksh|ash)
        case "$1" in
          --*) ;;
          -*c*) [ $# -gt 1 ] && analyze_string "$2" $((depth+1)) ;;
        esac ;;
    esac
  done
  return 0
}

count_positionals() {
  # R = the number of positional words after the word $1 in the array w of check_migrate,
  # skipping options and the values of the options that take one
  local i=0 n=${#w[@]} found=0 cnt=0
  while [ "$i" -lt "$n" ]; do
    if [ "$found" -eq 0 ]; then
      [ "${w[$i]}" = "$1" ] && found=1
    else
      case "${w[$i]}" in
        --database|--settings|--pythonpath|--verbosity|-v) i=$((i+1)) ;;
        -*) ;;
        *) cnt=$((cnt+1)) ;;
      esac
    fi
    i=$((i+1))
  done
  R=$cnt
}

# ---------------------------------------------------------------- paths
norm_path() {
  # R = $1 with Windows separators turned into forward slashes (Git Bash accepts C:/x)
  local p=$1
  case "$p" in [A-Za-z]:*) p=${p//"$BACKSLASH"//} ;; esac
  R=$p
}

set_dir() {
  # CUR_DIR follows a `cd` earlier in the same command line
  local d=$1
  norm_path "$d"; d=$R
  case "$d" in
    '~') d=${HOME:-$d} ;;
    '~/'*) d="${HOME:-}/${d#'~/'}" ;;
    /*|[A-Za-z]:/*) ;;
    -) return 0 ;;
    *) d="$CUR_DIR/$d" ;;
  esac
  CUR_DIR=$d
}

# ---------------------------------------------------------------- the migration rules
lower() {
  # R = $1 in lower case (ASCII), without external programs
  local s=$1 out="" c i=0 n=${#1}
  while [ "$i" -lt "$n" ]; do
    c=${s:i:1}
    case "$c" in
      A) c=a ;; B) c=b ;; C) c=c ;; D) c=d ;; E) c=e ;; F) c=f ;; G) c=g ;; H) c=h ;; I) c=i ;;
      J) c=j ;; K) c=k ;; L) c=l ;; M) c=m ;; N) c=n ;; O) c=o ;; P) c=p ;; Q) c=q ;; R) c=r ;;
      S) c=s ;; T) c=t ;; U) c=u ;; V) c=v ;; W) c=w ;; X) c=x ;; Y) c=y ;; Z) c=z ;;
    esac
    out="$out$c"; i=$((i+1))
  done
  R=$out
}

check_migrate() {
  # $@ = one simple command after wrappers. Finds the first migration tool word and decides.
  local -a w
  local i=0 n tool="" base k sub rest_words="" a
  w=("$@"); n=${#w[@]}
  while [ "$i" -lt "$n" ]; do
    base=${w[$i]##*/}; base=${base%.exe}; base=${base%.cmd}; base=${base%.CMD}
    case "$base" in
      alembic|manage.py|django-admin|rails|rake|prisma|flyway|liquibase|goose|dbmate|knex|sequelize|sequelize-cli|drizzle-kit|diesel|sqlx|atlas|typeorm|typeorm-ts-node-commonjs|typeorm-ts-node-esm)
        tool=$base; break ;;
      migrate)
        [ "$i" -eq 0 ] && { tool=$base; break; } ;;
      django)
        if [ "$i" -gt 0 ] && [ "${w[$((i-1))]}" = "-m" ]; then tool=django-admin; break; fi ;;
    esac
    i=$((i+1))
  done
  [ -z "$tool" ] && return 0
  k=$((i+1))
  # the remaining words, lower-cased, space-separated with a space at each end
  rest_words=" "
  while [ "$k" -lt "$n" ]; do
    lower "${w[$k]}"; rest_words="$rest_words$R "
    k=$((k+1))
  done
  START_DIRS=""
  i=0
  while [ "$i" -lt "$n" ]; do
    a=${w[$i]}
    case "$a" in
      *manage.py|*alembic.ini|*schema.prisma|*flyway.conf|*flyway.toml)
        case "$a" in */*) add_start "${a%/*}" ;; esac ;;
      --schema=*|--config=*|--configFiles=*) a=${a#*=}; case "$a" in */*) add_start "${a%/*}" ;; esac ;;
      -c|--config|--schema)
        if [ $((i+1)) -lt "$n" ]; then a=${w[$((i+1))]}; case "$a" in */*) add_start "${a%/*}" ;; esac; fi ;;
    esac
    i=$((i+1))
  done
  START_DIRS="$START_DIRS$NL$CUR_DIR"   # a config or manage.py named in the command wins over the working directory

  case "$tool" in
    alembic)
      case "$rest_words" in
        *' downgrade '*) never "alembic downgrade" "runs downgrade() steps that were not reviewed and usually drop tables or columns" ;;
        *' upgrade '*) gate "alembic upgrade" ;;
      esac ;;
    manage.py|django-admin)
      case "$rest_words" in
        *' flush '*|*' reset_db '*|*' sqlflush '*) never "manage.py flush" "deletes all data from the database" ;;
        *' migrate '*' zero '*) never "manage.py migrate <app> zero" "unapplies every migration of the app, dropping its tables" ;;
        *' migrate '*)
          count_positionals migrate
          if [ "$R" -ge 2 ]; then
            never "manage.py migrate <app> <migration>" "can unapply the app's later migrations, running reverse operations that were not reviewed"
          fi
          gate "manage.py migrate" ;;
      esac ;;
    rails|rake)
      case "$rest_words" in
        *' db:drop'*|*' db:reset'*|*' db:migrate:reset'*|*' db:setup'*|*' db:schema:load'*|*' db:structure:load'*|*' db:purge'*|*' db:truncate_all'*|*' db:seed:replant'*)
          never "rails db:drop/reset/setup/schema:load" "destroys the database or every row in it" ;;
        *' db:migrate:status'*|*' db:version'*) ;;
        *' db:rollback'*|*' db:migrate:down'*|*' db:migrate:redo'*)
          never "rails db:rollback" "runs down migrations that were not reviewed" ;;
        *' db:migrate '*' version='*|*' version='*' db:migrate '*)
          never "rails db:migrate VERSION=" "migrates to that version, running down migrations that were not reviewed when it is older than the current one" ;;
        *' db:migrate'*|*' db:prepare'*)
          case "$ASSIGNMENTS$rest_words" in
            *' VERSION='*' db:migrate '*)
              never "rails db:migrate VERSION=" "migrates to that version, running down migrations that were not reviewed when it is older than the current one" ;;
          esac
          gate "rails db:migrate" ;;
      esac ;;
    prisma)
      case "$rest_words" in
        *' migrate reset'*) never "prisma migrate reset" "drops the database and recreates it" ;;
        *' db push'*' --accept-data-loss'*|*' db push'*' --force-reset'*) never "prisma db push --accept-data-loss" "applies schema changes that Prisma itself says destroy data" ;;
        *' migrate deploy'*|*' migrate dev'*) gate "prisma migrate" ;;
      esac ;;
    flyway)
      case "$rest_words" in
        *' clean'*) never "flyway clean" "drops every object in the configured schemas" ;;
        *' undo'*) never "flyway undo" "runs undo migrations that were not reviewed" ;;
        *' -cleanonvalidationerror=true'*) never "flyway migrate -cleanOnValidationError=true" "drops every object in the schemas when validation fails" ;;
        *' migrate'*) gate "flyway migrate" ;;
      esac ;;
    liquibase)
      case "$rest_words" in
        *' drop-all'*|*' dropall'*) never "liquibase drop-all" "drops every object in the database" ;;
        *' rollback'*|*' update-testing-rollback'*|*' updatetestingrollback'*) never "liquibase rollback" "runs rollback changes that were not reviewed" ;;
        *' update'*) gate "liquibase update" ;;
      esac ;;
    migrate)
      case "$rest_words" in
        *' drop '*|*' drop') never "migrate drop" "drops everything in the database" ;;
        *' down '*|*' down'|*' force '*|*' goto '*) never "migrate down/force/goto" "runs down migrations or overrides the recorded version" ;;
        *' up '*|*' up') gate "migrate up" ;;
      esac ;;
    goose)
      case "$rest_words" in
        *' down'*|*' reset'*|*' redo'*) never "goose down/reset" "runs down migrations that were not reviewed" ;;
        *' up'*) gate "goose up" ;;
      esac ;;
    dbmate)
      case "$rest_words" in
        *' drop'*) never "dbmate drop" "drops the database" ;;
        *' down'*|*' rollback'*) never "dbmate rollback" "runs down migrations that were not reviewed" ;;
        *' up'*|*' migrate'*) gate "dbmate up" ;;
      esac ;;
    knex)
      case "$rest_words" in
        *' migrate:rollback'*|*' migrate:down'*) never "knex migrate:rollback" "runs down migrations that were not reviewed" ;;
        *' migrate:latest'*|*' migrate:up'*) gate "knex migrate:latest" ;;
      esac ;;
    sequelize|sequelize-cli)
      case "$rest_words" in
        *' db:drop'*) never "sequelize db:drop" "drops the database" ;;
        *' db:migrate:undo'*) never "sequelize db:migrate:undo" "runs down migrations that were not reviewed" ;;
        *' db:migrate'*) gate "sequelize db:migrate" ;;
      esac ;;
    typeorm|typeorm-ts-node-commonjs|typeorm-ts-node-esm)
      case "$rest_words" in
        *' schema:drop'*|*' schema:sync'*) never "typeorm schema:drop/sync" "drops or rewrites tables to match the entities" ;;
        *' migration:revert'*) never "typeorm migration:revert" "runs down migrations that were not reviewed" ;;
        *' migration:run'*) gate "typeorm migration:run" ;;
      esac ;;
    drizzle-kit)
      case "$rest_words" in
        *' push'*' --force'*) never "drizzle-kit push --force" "applies schema changes without asking about data loss" ;;
        *' migrate'*) gate "drizzle-kit migrate" ;;
      esac ;;
    diesel)
      case "$rest_words" in
        *' database reset'*|*' database drop'*) never "diesel database reset" "drops the database" ;;
        *' migration revert'*|*' migration redo'*) never "diesel migration revert" "runs down migrations that were not reviewed" ;;
        *' migration run'*|*' setup'*|*' database setup'*) gate "diesel migration run" ;;
      esac ;;
    sqlx)
      case "$rest_words" in
        *' database drop'*|*' database reset'*) never "sqlx database drop" "drops the database" ;;
        *' migrate revert'*) never "sqlx migrate revert" "runs down migrations that were not reviewed" ;;
        *' migrate run'*|*' database setup'*) gate "sqlx migrate run" ;;
      esac ;;
    atlas)
      case "$rest_words" in
        *' schema clean'*) never "atlas schema clean" "drops every object in the schema" ;;
        *' schema apply'*' --auto-approve'*) never "atlas schema apply --auto-approve" "applies a schema diff, which can drop tables or columns, without showing it first" ;;
        *' migrate down'*) never "atlas migrate down" "reverts applied migrations" ;;
        *' migrate apply'*) gate "atlas migrate apply" ;;
      esac ;;
  esac
  return 0
}

add_start() {
  local d
  set_dir_tmp "$CUR_DIR" "$1"; d=$R
  START_DIRS="$START_DIRS$NL$d"
}

set_dir_tmp() {
  local base=$1 d=$2
  norm_path "$d"; d=$R
  case "$d" in
    '~') d=${HOME:-$d} ;;
    '~/'*) d="${HOME:-}/${d#'~/'}" ;;
    /*|[A-Za-z]:/*) ;;
    *) d="$base/$d" ;;
  esac
  R=$d
}

never() {
  deny "droplock: blocked $1, which $2. This is a decision for the user, not for Claude. $TAIL"
}

find_marker() {
  # R = the project directory holding .droplock/review, searching upwards from each start dir
  local d prev start
  local IFS=$NL
  R=""
  for start in $START_DIRS; do
    norm_path "$start"; d=$R; R=""
    while [ -n "$d" ]; do
      if [ -f "$d/.droplock/review" ]; then R=$d; return 0; fi
      prev=$d
      d=${d%/*}
      [ "$d" = "$prev" ] && break
      case "$d" in [A-Za-z]:|'') break ;; esac
    done
  done
  return 0
}

gate() {
  # $1 = short name of the command. Denies unless the review record matches the files on disk.
  local what=$1 root line kind rest verdict="" approved="" g f rel seen rc
  local -a globs mfiles mhashes cur abs
  HOWTO="Run $REVIEW_SKILL first. It reviews the migrations and records them, and this command is then allowed for as long as the migration files stay exactly as reviewed."
  find_marker; root=$R
  if [ -z "$root" ]; then
    deny "droplock: $what runs database migrations that have not been reviewed (no .droplock/review record found from $CUR_DIR upwards). $HOWTO"
  fi
  globs=(); mfiles=(); mhashes=()
  while IFS= read -r line || [ -n "$line" ]; do
    line=${line%[[:cntrl:]]}
    kind=${line%% *}; rest=${line#* }
    case "$kind" in
      verdict) verdict=$rest ;;
      approved) approved=$rest ;;
      glob) globs+=("$rest") ;;
      file) mhashes+=("${rest%% *}"); mfiles+=("${rest#* }") ;;
    esac
  done < "$root/.droplock/review"
  if [ "${#globs[@]}" -eq 0 ] || [ "${#mfiles[@]}" -eq 0 ]; then
    deny "droplock: the review record in $root/.droplock is incomplete. $HOWTO"
  fi
  case "$verdict" in
    REVOKED) deny "droplock: the review of these migrations was revoked. $HOWTO" ;;
  esac

  cur=(); abs=(); seen=$NL
  shopt -s nullglob
  for g in "${globs[@]}"; do
    local IFS=''
    for f in "$root"/$g; do
      [ -f "$f" ] || continue
      rel=${f#"$root"/}
      case "$seen" in *"$NL$rel$NL"*) continue ;; esac
      seen="$seen$rel$NL"
      cur+=("$rel"); abs+=("$f")
    done
    unset IFS
  done
  shopt -u nullglob
  local i=0 nm=${#mfiles[@]} nc=${#cur[@]}
  while [ "$i" -lt "$nm" ] || [ "$i" -lt "$nc" ]; do
    if [ "$i" -ge "$nc" ]; then
      deny "droplock: the migration file ${mfiles[$i]} was reviewed but is gone now. The migrations changed since the review. $HOWTO"
    fi
    if [ "$i" -ge "$nm" ] || [ "${cur[$i]}" != "${mfiles[$i]}" ]; then
      deny "droplock: ${cur[$i]} is a migration file that was not part of the last review. $HOWTO"
    fi
    i=$((i+1))
  done
  EXPECTED=(${mhashes[@]+"${mhashes[@]}"}); EXPECTED_FILES=(${mfiles[@]+"${mfiles[@]}"})
  if type sha256sum >/dev/null 2>/dev/null; then
    sha256sum -- "${abs[@]}" | compare_hashes
  elif type shasum >/dev/null 2>/dev/null; then
    shasum -a 256 -- "${abs[@]}" | compare_hashes
  else
    deny "droplock: cannot hash the migration files (no sha256sum or shasum on PATH), so the review cannot be checked."
  fi
  rc=$?
  [ "$rc" -eq 2 ] && exit 2
  [ "$rc" -ne 0 ] && deny "droplock: could not hash the migration files to check them against the review. $HOWTO"
  case "$verdict" in
    BLOCK)
      case "$approved" in
        yes) ;;
        *) deny "droplock: the last review of these migrations ended in BLOCK: they destroy data. Do not work around this. Restate the critical findings to the user; if they accept the risk, they must run $APPROVE_SKILL themselves. Only then can $what go ahead." ;;
      esac ;;
    OK|REVIEW|WARN) ;;
    *) deny "droplock: the review record has an unknown verdict ($verdict). $HOWTO" ;;
  esac
  return 0
}

compare_hashes() {
  # Reads the hash tool's output (one line per file, in order) and compares it with EXPECTED.
  local line h i=0
  while IFS= read -r line; do
    h=${line%% *}; h=${h#"$BACKSLASH"}
    if [ "$i" -ge "${#EXPECTED[@]}" ] || [ "$h" != "${EXPECTED[$i]}" ]; then
      deny "droplock: ${EXPECTED_FILES[$i]:-a migration file} changed since the last review. $HOWTO"
    fi
    i=$((i+1))
  done
  [ "$i" -eq "${#EXPECTED[@]}" ] || deny "droplock: could not hash every migration file. $HOWTO"
  return 0
}

# ---------------------------------------------------------------- main
INPUT=""
IFS= read -r -d '' INPUT || true

case "$ENABLED" in [Ff][Aa][Ll][Ss][Ee]|0|[Nn][Oo]|[Oo][Ff][Ff]) no_objection ;; esac

json_string command; CMD=$R
dequote "$CMD"
case "$R" in
  *alembic*|*manage.py*|*django-admin*|*rails*|*rake*|*prisma*|*flyway*|*liquibase*|*migrate*|*goose*|*dbmate*|*knex*|*sequelize*|*typeorm*|*drizzle*|*diesel*|*sqlx*|*atlas*) ;;
  *) no_objection ;;
esac

if [ "${#CMD}" -gt "$MAX_LEN" ]; then
  deny "droplock: this command is too long (${#CMD} bytes) to check safely. Run the migration step on its own."
fi

on_exit() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ "$rc" -ne 2 ]; then
    echo "droplock: the migration check failed internally (exit $rc), so this command was not run. Run it on its own, or report the problem." >&2
    exit 2
  fi
}
trap on_exit EXIT

json_string cwd; norm_path "$R"; CUR_DIR=${R:-.}
ASSIGNMENTS=""; STDIN_TEXT=""
analyze_string "$CMD" 0
no_objection
