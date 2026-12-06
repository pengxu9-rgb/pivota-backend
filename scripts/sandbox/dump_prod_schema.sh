#!/usr/bin/env bash
# Prod's SCHEMA (no rows) plus its two migration ledgers, into the sandbox drop or prod's hold. Q15, runbook 10a (prod half).
#
# Runs IN PROD as a gated one-off Cloud Run job (VPC egress to the private Cloud SQL), on an image that has
# pg_dump/psql matching the server's major version, coreutils `timeout` and curl, e.g. FROM postgres:17 +
# curl. The backend image has neither. The checks below are a COARSE first
# filter (line-based, no SQL parser). The authoritative check is the sandbox half's parser,
# jobs/sandbox_schema_apply.py, also offline: `python -m jobs.sandbox_schema_apply check <schema.sql>
# <ledgers.sql>` (the human read of the first dump runs it). The FIRST dump also gets a human read before it reaches the
# sandbox (controller + the owner): it is written to the HOLD, a bucket in prod that only prod's owners read, and
# infra/gcp/sandbox/schema_hold_promote.sh copies exactly the files that were read into the drop. This script writes to
# one of the two and never reads either.
#
# Env:
#   PIVOTA_ENV=production         required: this script runs nowhere else
#   DATABASE_URL                  prod's (from its secret): postgresql://user[:password]@<ip-or-host>[:port]/db[?sslmode=...]
#                                 Never on argv: split into PG* env vars and a 0600 passfile.
#   SANDBOX_SCHEMA_GCS_URI        gs://pivota-sandbox-catalog-drop/<prefix>, the sandbox's drop, or
#                                 gs://pivota-prod-sandbox-schema-hold/<prefix>, prod's hold (both buckets are pinned)
#   STAMP                         optional, YYYYmmddTHHMMZ (default: now, UTC)
#   SCHEMA_DUMP_EXPECT_DATABASE   the live database:owner (the app's login), given when the run is armed (in no file)
#   SCHEMA_DUMP_LEDGER_FLOOR      schema_migrations=<rows>@<newest UTC>;startup_sql_migrations=... : never older than this
#   SCHEMA_DUMP_EXCLUDE_SCHEMAS   schemas that are not the sandbox's, reviewed and given when the run is armed (in no file):
#                                 names separated by one space, or the word none. A schema that is neither public, nor
#                                 the server's, nor one of these stops the dump, and so does anything dumped that depends
#                                 on one. The manifest holds the list's sha256, not the names.
#   SCHEMA_DUMP_LOCK_WAIT         optional, default 10s: pg_dump --lock-wait-timeout
#   SCHEMA_DUMP_DEADLINE_SECONDS  optional, default 600: hard cap on each pg_dump / psql call
#   SCHEMA_DUMP_LOCAL_OUT_DIR     tests only: write <dir>/<stamp>/... instead of uploading
#
# PROD IMPACT. Schema-only reads the catalogs and takes ACCESS SHARE on every table (no rows read).
# ACCESS SHARE conflicts only with ACCESS EXCLUSIVE, but a dump WAITING behind a pending DDL lock makes
# every later query queue behind it: --lock-wait-timeout makes it fail fast instead. pg_dump sets its OWN
# session's statement_timeout / lock_timeout / idle_in_transaction_session_timeout to 0 right after
# connecting (measured), so PGOPTIONS below caps psql and pg_dump's first query only; for pg_dump the
# caps are --lock-wait-timeout and the client-side deadline (coreutils `timeout`, required outside
# tests). The session is named sandbox-schema-dump in pg_stat_activity.
#
# WHAT LEAVES PROD: DDL with no owners, privileges, comments, publications, subscriptions, security labels
# or tablespaces; and the ledgers' rows as INSERTs over EXPLICIT columns only (a future ledger column is
# not carried): schema_migrations(id, applied_at) and startup_sql_migrations(filename, checksum, applied_at).
#
# CREDENTIAL: RUNBOOK 10a-role's read-only sandbox_schema_dump. Refused before any pg_dump (exit 3): a
# grant of the role's in any OTHER database of the instance, or here beyond CONNECT, USAGE on public and SELECT on public's
# tables; a superuser or a role that can create roles or databases; a member of ANY role (NOINHERIT does not stop
# SET ROLE, pg_write_all_data included); a role that owns, or may INSERT/UPDATE (any column)/DELETE/TRUNCATE,
# any table, view, foreign table or materialized view, or may USAGE/UPDATE (nextval/setval) a sequence; CREATE
# on the database or any schema; EXECUTE on a SECURITY DEFINER function outside pg_catalog.
#
# REFUSED (exit 3, nothing uploaded): CREATE SERVER / USER MAPPING / SUBSCRIPTION / PUBLICATION / ROLE /
# USER / GROUP / DATABASE / FOREIGN TABLE / EVENT TRIGGER, ALTER ROLE / USER / SYSTEM / SERVER / DATABASE /
# DEFAULT PRIVILEGES / FOREIGN TABLE, GRANT / REVOKE, SET ROLE / SESSION AUTHORIZATION, DO, row data, psql
# meta-commands but \restrict/\unrestrict, a carriage return, a missing completion trailer, fewer tables
# than the source, a pg_dump whose major version is not the server's, and any literal that looks like a
# secret or a person (email, key and token prefixes, DSN/password= passwords, phone numbers, long hex or
# base64) anywhere in the schema: function bodies, defaults, CHECKs, views, policies.
set -euo pipefail

SANDBOX_DROP_BUCKET="pivota-sandbox-catalog-drop"   # == config.sandbox_identity.SANDBOX_DROP_BUCKET (tested)
SCHEMA_HOLD_BUCKET="pivota-prod-sandbox-schema-hold"  # == infra/gcp/sandbox/config.sh HOLD_BUCKET (tested): in prod, owners read

die() { echo "dump_prod_schema REFUSED: $1" >&2; exit "${2:-2}"; }  # $1 = the message, $2 = the exit code

# --- the refusals, shared by the dump and by `check` -----------------------------------------------------
# At COLUMN 0, where pg_dump writes every top-level statement (USER MAPPING and SERVER included). A function
# body's indented INSERT/GRANT is body text, not a statement; a body line at column 0 that starts with one
# is refused too (fail closed, a human reads it). The sandbox half re-checks with a real tokenizer.
FORBIDDEN='^(CREATE[[:space:]]+(SERVER|USER|GROUP|ROLE|DATABASE|SUBSCRIPTION|PUBLICATION|FOREIGN[[:space:]]+TABLE|EVENT[[:space:]]+TRIGGER)|ALTER[[:space:]]+(ROLE|USER|GROUP|SYSTEM|SERVER|DATABASE|DEFAULT[[:space:]]+PRIVILEGES|FOREIGN[[:space:]]+TABLE)|GRANT[[:space:]]|REVOKE[[:space:]]|SET[[:space:]]+(ROLE|SESSION)|DO[[:space:]]|DO$|COPY[[:space:]]|INSERT[[:space:]]|SECURITY[[:space:]]+LABEL)'
# The same kinds as jobs/sandbox_schema_apply._SECRET_LITERAL (a test feeds both the same samples).
SECRETS='[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]*[A-Za-z]{2,}|(sk|rk|ak|pk)_(live|test)_[A-Za-z0-9]|sk-[A-Za-z0-9_-]{16,}|shpat_|ghp_|github_pat_|xox[abposr]-|whsec_|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.|://[^/[:space:]:@'"'"']+:[^@[:space:]/'"'"']+@|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd][[:space:]]*=[[:space:]]*[^[:space:],;'"'"')]|\+[1-9][0-9]{7,14}|[0-9]{3}[ .-][0-9]{3}[ .-][0-9]{4}|[0-9a-fA-F]{32,}|[A-Za-z0-9+/]{40,}={0,2}'
# The one literal the secret scan lets through, blanked to '' (quotes kept, so nothing on either side joins)
# before it runs: the identity fold's translate() target, a public code constant (migration 260's
# catalog_products_identity_fold, the gateway's IDENTITY_FOLDED) whose 49 letters match the long-base64 kind.
# Only this exact quoted string: one letter more, less or different, or any other long run, still refuses.
# == jobs/sandbox_schema_apply._IDENTITY_FOLD_LITERAL (tested).
IDENTITY_FOLD_LITERAL="'AAAAAAEEEEIIIIOOOOOUUUUYaaaaaaeeeeiiiiooooouuuuyy'"
LEDGER_LINE="^(-- .*|INSERT INTO public\\.schema_migrations \\(id, applied_at\\) VALUES \\('[^';\\\\]*', '[^';\\\\]*'\\);|INSERT INTO public\\.startup_sql_migrations \\(filename, checksum, applied_at\\) VALUES \\('[^';\\\\]*', '[^';\\\\]*', '[^';\\\\]*'\\);)$"

check_files() {  # check_files <schema.sql> <ledgers.sql>; dies with exit 3 on a refusal
  local schema="$1" ledgers="$2" hits meta bad rc=0
  # Every grep, sed, tr and sort here runs under `env LC_ALL=C` (never a bare LC_ALL=C inside $( ), see the
  # bash 3.2 note below): bytes, as the apply's ASCII-range regexes see them. In a UTF-8 locale (the dump
  # image's LANG) GNU grep's [A-Za-z] also matches accented letters, so the identity fold's accented source
  # letters read as a long base64 run.
  # Not exported for the whole script: pg_dump's and psql's encoding handling stays as it is.
  # A bare CR ends a -- comment for PostgreSQL but not for a line-based reader: refused outright. A plain
  # command with its status kept, no pipeline: bash 5.3's `$( { grep || true; } | awk )` under pipefail
  # failed 5% of runs here (measured), which set -e turns into a silent exit.
  env LC_ALL=C grep -q $'\r' "$schema" "$ledgers" || rc=$?
  case "$rc" in
    0) die "dump carries a carriage return" 3 ;;
    1) ;;
    *) die "could not scan the dump for carriage returns" 3 ;;
  esac
  tail -5 "$schema" | env LC_ALL=C grep -q 'PostgreSQL database dump complete' || die "schema dump has no completion trailer" 3
  tail -1 "$ledgers" | env LC_ALL=C grep -qx -- '-- sandbox ledger dump complete' || die "ledger dump has no completion trailer" 3
  # Case-insensitive: a hand-written `create user mapping` is as forbidden as pg_dump's upper-case one.
  hits=$( { env LC_ALL=C grep -Eio "$FORBIDDEN" "$schema" || true; } | env LC_ALL=C tr '[:lower:]' '[:upper:]' \
    | env LC_ALL=C tr -s '[:space:]' ' ' | env LC_ALL=C sort -u | env LC_ALL=C tr '\n' ',')
  [ -z "$hits" ] || die "schema dump carries a forbidden statement: $hits" 3
  # Captured, never `| grep -q`: under pipefail an early-exiting grep -q can SIGPIPE the writer and turn a
  # FOUND line into a non-zero pipeline, i.e. a check that silently passes.
  meta=$( { env LC_ALL=C grep -Eh '^\\' "$schema" "$ledgers" || true; } | { env LC_ALL=C grep -Ev '^\\(restrict|unrestrict) [A-Za-z0-9]+$' || true; } )
  [ -z "$meta" ] || die "dump carries a psql meta-command other than \\restrict/\\unrestrict" 3
  # Literal secrets: the kind of the hit only, never the hit.
  # Comments and pg_dump's own \restrict/\unrestrict lines (a random 64-character key) are not scanned.
  # Counted to the end, never cut short (no head): a reader that stops early SIGPIPEs sed, which has no
  # `|| true` (a sed error must stop the script, never read as "no hits"), and pipefail + set -e would then
  # exit 141 with no reason. wc prints a byte count only, never a hit.
  hits=$( { env LC_ALL=C grep -Ev '^(--|\\(restrict|unrestrict) )' "$schema" || true; } \
    | env LC_ALL=C sed "s/$IDENTITY_FOLD_LITERAL/''/g" | { env LC_ALL=C grep -Eo "$SECRETS" || true; } | wc -c | env LC_ALL=C tr -d ' ' )
  case "$hits" in ''|*[!0-9]*) die "could not scan the schema dump for secret-like literals" 3 ;; esac
  [ "$hits" -eq 0 ] || die "schema dump carries a literal that looks like a secret or a person (email, key, token, password, phone, long hex/base64); a human must read it" 3
  bad=$( { env LC_ALL=C grep -Ev "$LEDGER_LINE" "$ledgers" || true; } )
  [ -z "$bad" ] || die "ledger dump carries a line that is not an explicit-column ledger INSERT" 3
}

if [ "${1:-}" = "check" ]; then  # tests and the human read: run only the refusals on two files
  [ "$#" -eq 3 ] || die "usage: dump_prod_schema.sh check <schema.sql> <ledgers.sql>"
  check_files "$2" "$3"
  echo "dump_prod_schema CHECK OK"
  exit 0
fi

# --- environment -----------------------------------------------------------------------------------------
# libpq reads these too, and some outrank the DSN (PGHOSTADDR, PGSERVICE): only what is set below may be there.
unset ${!PG@}
[ "${PIVOTA_ENV:-}" = "production" ] || die "runs only where PIVOTA_ENV=production"
[ -n "${DATABASE_URL:-}" ] || die "DATABASE_URL is not set"
STAMP="${STAMP:-$(date -u +%Y%m%dT%H%MZ)}"
[[ "$STAMP" =~ ^[0-9]{8}T[0-9]{4}Z$ ]] || die "STAMP must look like YYYYmmddTHHMMZ"
LOCK_WAIT="${SCHEMA_DUMP_LOCK_WAIT:-10s}"
DEADLINE="${SCHEMA_DUMP_DEADLINE_SECONDS:-600}"
[[ "$LOCK_WAIT" =~ ^[0-9]+(ms|s)$ ]] || die "SCHEMA_DUMP_LOCK_WAIT must look like 10s or 500ms"
[[ "$DEADLINE" =~ ^[0-9]+$ ]] || die "SCHEMA_DUMP_DEADLINE_SECONDS must be a whole number"
if [ -n "${SCHEMA_DUMP_LOCAL_OUT_DIR:-}" ]; then
  MODE=local; WHERE=local
else
  URI="${SANDBOX_SCHEMA_GCS_URI:-}"
  [[ "$URI" =~ ^gs://([a-z0-9._-]+)(/([A-Za-z0-9._/-]*))?$ ]] || die "SANDBOX_SCHEMA_GCS_URI must be gs://$SANDBOX_DROP_BUCKET/<prefix> or gs://$SCHEMA_HOLD_BUCKET/<prefix>"
  BUCKET="${BASH_REMATCH[1]}"; PREFIX="${BASH_REMATCH[3]%/}"
  case "$BUCKET" in
    "$SANDBOX_DROP_BUCKET") MODE=gcs; WHERE=drop ;;
    "$SCHEMA_HOLD_BUCKET") MODE=gcs; WHERE=hold ;;
    *) die "SANDBOX_SCHEMA_GCS_URI must name the sandbox drop bucket or prod's hold bucket" ;;
  esac
  case "$PREFIX" in *..*) die "SANDBOX_SCHEMA_GCS_URI prefix may not contain '..'" ;; esac
fi
# WHICH DATABASE: the instance holds others, and a dump of one that is no longer live is complete, consistent
# and OLD. Nobody but the server says where we are: its current_database() must be the name given when the run
# is armed, and it must have the LIVE_FLOOR tables, owned by the app's login (typed by no one: the same list as
# jobs/sandbox_source_identity.LIVE_FLOOR). And its migration ledgers may not be behind the floor: the heads read on
# the app's own connection, or the previous drop's manifest's, whichever is newer.
EXPECT_DATABASE="${SCHEMA_DUMP_EXPECT_DATABASE:-}"
LEDGER_FLOOR="${SCHEMA_DUMP_LEDGER_FLOOR:-}"
LIVE_FLOOR="a2a_rail_manual_resolution_audit merchant_agent_checkout_facts partner_agent_merchant_blocks"
[[ "$EXPECT_DATABASE" =~ ^([A-Za-z0-9_-]{1,63}):([A-Za-z0-9_.@-]{1,63})$ ]] || die "SCHEMA_DUMP_EXPECT_DATABASE is not set (the live database:owner, given when the run is armed)"
EXPECT_OWNER="${BASH_REMATCH[2]}"; EXPECT_DATABASE="${BASH_REMATCH[1]}"
# A row count of at least 1 and a real time: 0@- and the like prove nothing, so they are no floor.
FLOOR_TIME='20[0-9][0-9]-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z'
FLOOR_ONE="(schema_migrations|startup_sql_migrations)=[1-9][0-9]{0,5}@$FLOOR_TIME"
[[ "$LEDGER_FLOOR" =~ ^$FLOOR_ONE(\;$FLOOR_ONE)?$ ]] \
  || die "SCHEMA_DUMP_LEDGER_FLOOR must look like schema_migrations=71@2026-11-01T00:00:00Z;startup_sql_migrations=..."
EXCLUDED_SCHEMAS="${SCHEMA_DUMP_EXCLUDE_SCHEMAS:-}"
[[ "$EXCLUDED_SCHEMAS" =~ ^[a-z_][a-z0-9_]{0,62}(\ [a-z_][a-z0-9_]{0,62})*$ ]] \
  || die "SCHEMA_DUMP_EXCLUDE_SCHEMAS must be plain names separated by one space, or none"
EXCLUDED_NAMES="$EXCLUDED_SCHEMAS"
[ "$EXCLUDED_SCHEMAS" != none ] || EXCLUDED_SCHEMAS=""
for s in $EXCLUDED_SCHEMAS; do
  case "$s" in public|none|pg_*|information_schema) die "SCHEMA_DUMP_EXCLUDE_SCHEMAS may not name public, none or a schema of the server's" ;; esac
done
sql_list() { local out="" w; for w in $1; do out="$out${out:+,}'$w'"; done; printf '%s' "$out"; }  # nothing: array[], not array[NULL], which compares as unknown
if command -v timeout >/dev/null; then
  capped() { timeout --signal=TERM "$DEADLINE" "$@"; }
  capped_holder() { timeout --signal=TERM "$((DEADLINE * 3))" "$@"; }  # open while all the others run
elif [ "$MODE" = local ]; then
  capped() { "$@"; }  # tests on a laptop without coreutils
  capped_holder() { "$@"; }
else
  die "coreutils timeout is required: every prod call has a deadline"
fi

WORK="$(mktemp -d)"; chmod 700 "$WORK"; trap 'rm -rf "$WORK"' EXIT

# The DSN never goes on argv: libpq env vars plus a 0600 passfile.
# The user and password are RFC 3986 userinfo: only %XX is decoded, and '+' and '\' are themselves (no form
# decoding, and never printf %b over the value, which would read a backslash as an escape). A '%' without two hex
# digits after it, or a control byte decoded or plain (%00-%1F, %7F: a shell value cannot hold NUL and a newline
# would end the passfile's line), is refused. Pure bash: the dump image has no python.
urldecode() {
  local s="$1" out="" hex chunk
  while [ -n "$s" ]; do
    case "$s" in
      %[0-9A-Fa-f][0-9A-Fa-f]*)
        hex="${s:1:2}"
        case "$hex" in [01][0-9A-Fa-f]|7[Ff]) return 1 ;; esac
        out="$out$(printf "\\x$hex")"; s="${s:3}" ;;
      %*) return 1 ;;
      *) chunk="${s%%\%*}"  # everything up to the next '%', as it is, but no control byte typed in plain either
         case "$chunk" in *[[:cntrl:]]*) return 1 ;; esac
         out="$out$chunk"; s="${s#"$chunk"}" ;;
    esac
  done
  printf '%s' "$out"
}
DSN="${DATABASE_URL/postgresql+asyncpg:\/\//postgresql://}"
re='^postgres(ql)?://([^:@/?]+)(:([^@/?]*))?@([A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(:([0-9]{1,5}))?/([A-Za-z0-9_.-]+)(\?(sslmode=[a-z-]+))?$'
[[ "$DSN" =~ $re ]] || die "DATABASE_URL is not of the form postgresql://user:password@host[:port]/db[?sslmode=...]"
export PGUSER PGHOST PGPORT PGDATABASE PGPASSFILE PGSSLMODE
PGUSER="$(urldecode "${BASH_REMATCH[2]}")" || die "DATABASE_URL's user has a control byte or a % that is not a %XX of a printable byte"
PGHOST="${BASH_REMATCH[5]}"; PGPORT="${BASH_REMATCH[7]:-5432}"
PGDATABASE="${BASH_REMATCH[8]}"; PGSSLMODE="${BASH_REMATCH[10]#sslmode=}"; PGSSLMODE="${PGSSLMODE:-prefer}"
PGPASSFILE="$WORK/pgpass"
PASSWORD_RAW="${BASH_REMATCH[4]:-}"
PASSWORD="$(urldecode "$PASSWORD_RAW")" || die "DATABASE_URL's password has a control byte or a % that is not a %XX of a printable byte"
( umask 077; esc() { local v="${1//\\/\\\\}"; printf '%s' "${v//:/\\:}"; }
  printf '%s:%s:%s:%s:%s\n' "$(esc "$PGHOST")" "$PGPORT" "$(esc "$PGDATABASE")" "$(esc "$PGUSER")" \
    "$(esc "$PASSWORD")" > "$PGPASSFILE" )
unset DATABASE_URL DSN PASSWORD_RAW PASSWORD
# Every psql and pg_dump below is -w (--no-password): one that the passfile does not answer fails at once, and never
# prompts, so no call can wait on a terminal (a pooler that routes it to another database, a changed password).
export PGAPPNAME=sandbox-schema-dump
# Every session is READ ONLY, whatever the role's defaults (a client option outranks a role setting): even a
# credential that slipped past the check below could not write, create a large object or ALTER a role or a
# function. The check then proves the session it runs in is read-only (8155964d4 review, (f)).
# search_path is pinned too, pg_temp last: a per-role or per-database search_path plus a look-alike view in
# public must not blind the check below (the d66c349c9 review, finding 2). It also names every catalog.
export PGOPTIONS="-c statement_timeout=120s -c idle_in_transaction_session_timeout=60s -c default_transaction_read_only=on -c search_path=pg_catalog,pg_temp"
# The dump must come from pg_dump of the SERVER's major version: a newer pg_dump writes settings an older
# server rejects (pg_dump 17: SET transaction_timeout), and the sandbox apply refuses a mismatch too.
PG_DUMP_VERSION=$(pg_dump --version | sed -nE 's/^pg_dump \(PostgreSQL\) ([0-9]+(\.[0-9]+)*).*/\1/p')
[[ "$PG_DUMP_VERSION" =~ ^[0-9]+ ]] || die "could not read pg_dump's version"
SERVER_NUM=$(capped psql -wXAtc "SHOW server_version_num")
[[ "$SERVER_NUM" =~ ^[0-9]+$ ]] || die "could not read the server's version" 3
[ "${PG_DUMP_VERSION%%.*}" = "$((SERVER_NUM / 10000))" ] \
  || die "pg_dump ${PG_DUMP_VERSION%%.*} is not the server's major version $((SERVER_NUM / 10000))" 3
echo "dump_prod_schema: pg_dump $PG_DUMP_VERSION server_version_num=$SERVER_NUM stamp=$STAMP mode=$MODE lock_wait=$LOCK_WAIT deadline=${DEADLINE}s"

# --- the database must be the expected, live one, and hold no schema we have not reviewed --------------------------
source_verdict() {  # asked of the holder itself, whose snapshot all the others read
  ask "select case
    when pg_catalog.current_database()::pg_catalog.text is distinct from '$EXPECT_DATABASE' then 'database'
    when exists (select 1 from pg_catalog.unnest(array[$(sql_list "$LIVE_FLOOR")]) t
                  where not exists (select 1 from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace
                    join pg_catalog.pg_roles r on r.oid = c.relowner where n.nspname = 'public' and c.relname = t and c.relkind = 'r'
                      and r.rolname = '$EXPECT_OWNER')) then 'floor'
    when exists (select 1 from pg_catalog.pg_namespace n where n.nspname not in ('pg_catalog', 'information_schema', 'public')
                  and n.nspname !~ '^pg_(toast|temp_[0-9]+|toast_temp_[0-9]+)\$'
                  and n.nspname::pg_catalog.text <> all (array[$(sql_list "$EXCLUDED_SCHEMAS")]::pg_catalog.text[])) then 'schema'
    else 'ok' end;"
}
# --- one snapshot, in one session that has been checked, for everything that is read ---------------------------------
# Each psql and pg_dump is a connection of its own, and between two of them a name can come to mean another database (a
# rename, a pooler). So one session proves where it is, exports its snapshot and stays open; every other connection
# imports it, which the server refuses in any other database. It also makes every read one point in time.
mkfifo "$WORK/ask" "$WORK/answer"
capped_holder psql -wXAtq -v ON_ERROR_STOP=1 < "$WORK/ask" > "$WORK/answer" 2>"$WORK/holder.err" & HOLDER=$!
disown "$HOLDER"  # its end is not a message of this script's
exec 3>"$WORK/ask" 4<"$WORK/answer"
trap 'exec 3>&- 4<&-; kill "$HOLDER" 2>/dev/null || true; rm -rf "$WORK"' EXIT
# The answer is one line; a holder that failed, or was ended by its cap, answers nothing, and that is a refusal.
ask() {
  trap '' PIPE  # a holder that is gone must be this script's refusal, not its death
  printf '%s\n' "$1" >&3 2>/dev/null || true
  trap - PIPE
  IFS= read -r ANSWER <&4 || ANSWER=""
}
printf '%s\n' "begin isolation level repeatable read read only; set local idle_in_transaction_session_timeout = 0;" >&3
ask "select pg_catalog.pg_export_snapshot();"; SNAPSHOT="$ANSWER"
[[ "$SNAPSHOT" =~ ^[0-9A-F]+-[0-9A-F]+-[0-9]+$ ]] || die "could not open the session every other one reads with" 3
query() {  # query <sql>: in the holder's snapshot, so in its database
  capped psql -wXAtq -v ON_ERROR_STOP=1 -c "begin isolation level repeatable read read only" -c "set transaction snapshot '$SNAPSHOT'" -c "$1" \
    || die "a read in the checked session's snapshot failed (the session is gone, or this connection is in another database)" 3
}
must_be_the_source() {
  source_verdict
  case "$ANSWER" in
    ok) ;;
    database) die "this connection is not in the expected database" 3 ;;
    floor) die "this database lacks what the live one has, owned by the app's login ($LIVE_FLOOR)" 3 ;;
    schema) die "the database has a schema that is neither public nor on the reviewed exclusion list; review it first" 3 ;;
    *) die "could not check which database this is" 3 ;;
  esac
}
must_be_the_source
# Nothing that is dumped may depend on an excluded schema. An object's schema is its own, or that of the table its
# constraint, default, rule, trigger, policy or column belongs to; one we cannot place counts as dumped (refused).
DEPENDENTS=$(query "
with excluded as (select oid from pg_catalog.pg_namespace where nspname::pg_catalog.text = any (array[$(sql_list "$EXCLUDED_SCHEMAS")]::pg_catalog.text[])),
at(classid, objid, ns) as (
  select 'pg_catalog.pg_class'::regclass::oid, oid, relnamespace from pg_catalog.pg_class
  union all select 'pg_catalog.pg_type'::regclass, oid, typnamespace from pg_catalog.pg_type
  union all select 'pg_catalog.pg_proc'::regclass, oid, pronamespace from pg_catalog.pg_proc
  union all select 'pg_catalog.pg_operator'::regclass, oid, oprnamespace from pg_catalog.pg_operator
  union all select 'pg_catalog.pg_opclass'::regclass, oid, opcnamespace from pg_catalog.pg_opclass
  union all select 'pg_catalog.pg_opfamily'::regclass, oid, opfnamespace from pg_catalog.pg_opfamily
  union all select 'pg_catalog.pg_collation'::regclass, oid, collnamespace from pg_catalog.pg_collation
  union all select 'pg_catalog.pg_ts_config'::regclass, oid, cfgnamespace from pg_catalog.pg_ts_config
  union all select 'pg_catalog.pg_ts_dict'::regclass, oid, dictnamespace from pg_catalog.pg_ts_dict
  union all select 'pg_catalog.pg_statistic_ext'::regclass, oid, stxnamespace from pg_catalog.pg_statistic_ext
  union all select 'pg_catalog.pg_constraint'::regclass, oid, connamespace from pg_catalog.pg_constraint
  union all select 'pg_catalog.pg_default_acl'::regclass, oid, defaclnamespace from pg_catalog.pg_default_acl
  union all select 'pg_catalog.pg_namespace'::regclass, oid, oid from pg_catalog.pg_namespace
  union all select 'pg_catalog.pg_attrdef'::regclass, d.oid, c.relnamespace from pg_catalog.pg_attrdef d join pg_catalog.pg_class c on c.oid = d.adrelid
  union all select 'pg_catalog.pg_rewrite'::regclass, r.oid, c.relnamespace from pg_catalog.pg_rewrite r join pg_catalog.pg_class c on c.oid = r.ev_class
  union all select 'pg_catalog.pg_trigger'::regclass, t.oid, c.relnamespace from pg_catalog.pg_trigger t join pg_catalog.pg_class c on c.oid = t.tgrelid
  union all select 'pg_catalog.pg_policy'::regclass, p.oid, c.relnamespace from pg_catalog.pg_policy p join pg_catalog.pg_class c on c.oid = p.polrelid)
select count(*) from pg_catalog.pg_depend d
  join at r on r.classid = d.refclassid and r.objid = d.refobjid and r.ns in (select oid from excluded)
  left join at o on o.classid = d.classid and o.objid = d.objid
 where coalesce(o.ns not in (select oid from excluded), true)
   and coalesce(o.ns <> 'pg_toast'::regnamespace, true)
   and not (d.classid = 'pg_catalog.pg_trigger'::regclass and exists (
     select 1 from pg_catalog.pg_trigger t join pg_catalog.pg_class c on c.oid = t.tgrelid
      where t.oid = d.objid and t.tgisinternal and t.tgconstraint <> 0 and exists (
        select 1 from pg_catalog.pg_constraint k where k.oid = t.tgconstraint and k.connamespace in (select oid from excluded))))")
[[ "$DEPENDENTS" =~ ^[0-9]+$ ]] || die "could not check what depends on an excluded schema" 3
[ "$DEPENDENTS" = 0 ] || die "$DEPENDENTS dumped objects depend on an excluded schema; it cannot be left out" 3
# The other way round a dependency is the excluded schema's own business (a foreign key out of it), but for one: a child
# or partition in it of a table outside it would be left out without a word.
CHILDREN=$(query "select count(*) from pg_catalog.pg_inherits h join pg_catalog.pg_class c on c.oid = h.inhrelid
  join pg_catalog.pg_class p on p.oid = h.inhparent where (c.relnamespace in (select oid from pg_catalog.pg_namespace
    where nspname::pg_catalog.text = any (array[$(sql_list "$EXCLUDED_SCHEMAS")]::pg_catalog.text[])))
  is distinct from (p.relnamespace in (select oid from pg_catalog.pg_namespace
    where nspname::pg_catalog.text = any (array[$(sql_list "$EXCLUDED_SCHEMAS")]::pg_catalog.text[])))")
[[ "$CHILDREN" =~ ^[0-9]+$ ]] || die "could not check what an excluded schema inherits" 3
[ "$CHILDREN" = 0 ] || die "$CHILDREN tables inherit across an excluded schema's border; it cannot be left out" 3

# --- the credential must be READ-ONLY (infra T6: the second lock behind the dedicated role) ------------------
# RUNBOOK 10a-role's sandbox_schema_dump has SELECT only. default_transaction_read_only is only a default and
# TEMP comes in via PUBLIC, so THIS check is what makes a wrong credential (prod's full DATABASE_URL, say)
# fail closed: a superuser, or a role that owns or may write any table, never dumps. Read-only query.
WRITABLE=$(query "select case
    when pg_catalog.current_setting('transaction_read_only') <> 'on'
      or pg_catalog.current_setting('default_transaction_read_only') <> 'on' then 'rw'
    when (select rolsuper or rolcreaterole or rolcreatedb or rolreplication or rolbypassrls
            from pg_catalog.pg_roles where rolname = current_user) then 'role'
    when exists (select 1 from pg_catalog.pg_auth_members m join pg_catalog.pg_roles r on r.oid = m.member
                  where r.rolname = current_user) then 'member'
    -- a per-role setting other than the read-only default (ALTER ROLE ... SET persists across sessions)
    when exists (select 1 from pg_catalog.pg_db_role_setting s, unnest(s.setconfig) c
                  where s.setrole = (select oid from pg_catalog.pg_roles where rolname = current_user)
                    and c <> 'default_transaction_read_only=on') then 'settings'
    when exists (select 1 from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace
                  where c.relkind in ('r', 'p', 'S', 'v', 'f', 'm')
                   -- system schemas excluded: PUBLIC may UPDATE pg_catalog.pg_settings (that is how SET works)
                   and n.nspname not in ('pg_catalog', 'information_schema') and n.nspname not like 'pg_toast%'
                   and (c.relowner = (select oid from pg_catalog.pg_roles where rolname = current_user)
                        or case when c.relkind = 'S'
                                then has_sequence_privilege(current_user, c.oid, 'UPDATE')
                                     or has_sequence_privilege(current_user, c.oid, 'USAGE')
                                else has_any_column_privilege(current_user, c.oid, 'INSERT')
                                     or has_any_column_privilege(current_user, c.oid, 'UPDATE')
                                     or has_table_privilege(current_user, c.oid, 'DELETE')
                                     or has_table_privilege(current_user, c.oid, 'TRUNCATE') end)) then 'table'
    -- owner of anything else: a function or type can be ALTERed (SECURITY DEFINER), a large object written
    when exists (select 1 from pg_catalog.pg_shdepend d where d.refclassid = 'pg_authid'::regclass and d.deptype = 'o'
                  and d.refobjid = (select oid from pg_catalog.pg_roles where rolname = current_user))
      or exists (select 1 from pg_catalog.pg_proc p where p.proowner = (select oid from pg_catalog.pg_roles where rolname = current_user))
      or exists (select 1 from pg_catalog.pg_type t where t.typowner = (select oid from pg_catalog.pg_roles where rolname = current_user))
      or exists (select 1 from pg_catalog.pg_namespace n where n.nspowner = (select oid from pg_catalog.pg_roles where rolname = current_user))
      or exists (select 1 from pg_catalog.pg_largeobject_metadata l
                  where l.lomowner = (select oid from pg_catalog.pg_roles where rolname = current_user)) then 'owns'
    -- a large object it may write: lo_compat_privileges lets anyone, an ACL lets it or PUBLIC
    when pg_catalog.current_setting('lo_compat_privileges') <> 'off'
      or exists (select 1 from pg_catalog.pg_largeobject_metadata l, aclexplode(l.lomacl) a
                  where a.privilege_type = 'UPDATE'
                    and a.grantee in (0, (select oid from pg_catalog.pg_roles where rolname = current_user))) then 'lo'
    -- privileges that change persistent state without writing a row (the d66c349c9 review, finding 1): a trigger
    -- or a foreign key on a prod table, MAINTAIN (17: VACUUM FULL, CLUSTER, REFRESH), a user mapping, a parameter
    when exists (select 1 from pg_catalog.pg_class c, pg_catalog.aclexplode(c.relacl) a
                  where a.grantee in (0, (select oid from pg_catalog.pg_roles where rolname = current_user)) and a.privilege_type in ('TRIGGER', 'REFERENCES', 'MAINTAIN'))
      or exists (select 1 from pg_catalog.pg_attribute t, pg_catalog.aclexplode(t.attacl) a
                  where a.grantee in (0, (select oid from pg_catalog.pg_roles where rolname = current_user)) and a.privilege_type = 'REFERENCES')
      or exists (select 1 from pg_catalog.pg_foreign_server f, pg_catalog.aclexplode(f.srvacl) a
                  where a.grantee in (0, (select oid from pg_catalog.pg_roles where rolname = current_user)))
      or exists (select 1 from pg_catalog.pg_foreign_data_wrapper w, pg_catalog.aclexplode(w.fdwacl) a
                  where a.grantee in (0, (select oid from pg_catalog.pg_roles where rolname = current_user)))
      or exists (select 1 from pg_catalog.pg_parameter_acl p, pg_catalog.aclexplode(p.paracl) a
                  where a.grantee in (0, (select oid from pg_catalog.pg_roles where rolname = current_user))) then 'priv'
    when has_database_privilege(current_database(), 'CREATE')
      or exists (select 1 from pg_catalog.pg_namespace n where n.nspname not like 'pg_temp%' and n.nspname not like 'pg_toast%'
                   and has_schema_privilege(current_user, n.oid, 'CREATE')) then 'create'
    when exists (select 1 from pg_catalog.pg_proc p join pg_catalog.pg_namespace n on n.oid = p.pronamespace
                  where p.prosecdef and n.nspname not in ('pg_catalog', 'information_schema')
                    and has_function_privilege(current_user, p.oid, 'EXECUTE')) then 'definer'
    -- the role's grants, in EVERY database of the instance (jobs/sandbox_source_identity's rule, inside the dump itself):
    -- none elsewhere, none on a shared object; here CONNECT, USAGE on public and SELECT on public's tables, none
    -- grantable, no column, nothing of any other kind (default privileges, a type, a policy, ...). PUBLIC's are not here.
    when exists (select 1 from pg_catalog.pg_shdepend d, pg_catalog.pg_database me where me.datname = current_database()
                  and d.refclassid = 'pg_catalog.pg_authid'::regclass and d.deptype <> 'o'
                  and d.refobjid = (select oid from pg_catalog.pg_roles where rolname = current_user)
                  and not (d.dbid = me.oid and d.deptype = 'a' and d.classid in ('pg_catalog.pg_class'::regclass, 'pg_catalog.pg_namespace'::regclass))
                  and not (d.dbid = 0 and d.deptype = 'a' and d.classid = 'pg_catalog.pg_database'::regclass and d.objid = me.oid))
      or (select coalesce(array_agg(a.privilege_type::text || a.is_grantable::text), '{}') from pg_catalog.pg_database d, pg_catalog.aclexplode(d.datacl) a
           where d.datname = current_database() and a.grantee = (select oid from pg_catalog.pg_roles where rolname = current_user)) <> array['CONNECTfalse']
      or (select coalesce(array_agg(n.nspname::text || a.privilege_type::text || a.is_grantable::text), '{}') from pg_catalog.pg_namespace n, pg_catalog.aclexplode(n.nspacl) a
           where a.grantee = (select oid from pg_catalog.pg_roles where rolname = current_user)) <> array['publicUSAGEfalse']
      or exists (select 1 from pg_catalog.pg_class c, pg_catalog.aclexplode(c.relacl) a
                  where a.grantee = (select oid from pg_catalog.pg_roles where rolname = current_user)
                    and (a.privilege_type <> 'SELECT' or a.is_grantable or c.relkind not in ('r', 'p')
                         or c.relnamespace <> 'public'::regnamespace))
      or exists (select 1 from pg_catalog.pg_attribute t, pg_catalog.aclexplode(t.attacl) a
                  where a.grantee = (select oid from pg_catalog.pg_roles where rolname = current_user)) then 'grants'
    else 'none' end") || die "could not check the credential's privileges" 3
case "$WRITABLE" in
  none) ;;
  rw) die "the dump's session is not read-only (default_transaction_read_only did not take effect)" 3 ;;
  grants) die "the dump credential's grants, over the whole instance, are not CONNECT here, USAGE on public and SELECT on public's tables" 3 ;;
  settings) die "the dump credential has per-role settings (ALTER ROLE ... SET) besides default_transaction_read_only=on" 3 ;;
  owns) die "the dump credential owns a function, type, schema, large object or other object; use RUNBOOK 10a-role's read-only role" 3 ;;
  priv) die "the dump credential may create a trigger or a foreign key, MAINTAIN a table, use a foreign server or set a parameter" 3 ;;
  lo) die "the dump credential may write a large object (an ACL, or lo_compat_privileges on)" 3 ;;
  role) die "the dump credential is a superuser or can create roles/databases; use RUNBOOK 10a-role's read-only role" 3 ;;
  member) die "the dump credential is a member of another role (SET ROLE would lend it that role's rights); use RUNBOOK 10a-role's read-only role" 3 ;;
  table) die "the dump credential owns or may write a table, view, sequence or column; use RUNBOOK 10a-role's read-only role" 3 ;;
  create) die "the dump credential may CREATE in the database or a schema; use RUNBOOK 10a-role's read-only role" 3 ;;
  definer) die "the dump credential may EXECUTE a SECURITY DEFINER function; use RUNBOOK 10a-role's read-only role" 3 ;;
  *) die "could not check the credential's privileges" 3 ;;
esac

# --- the schema --------------------------------------------------------------------------------------------
EXCLUDE_ARGS=(); for s in $EXCLUDED_SCHEMAS; do EXCLUDE_ARGS+=("--exclude-schema=$s"); done
capped pg_dump --no-password --snapshot="$SNAPSHOT" --lock-wait-timeout="$LOCK_WAIT" --schema-only --no-owner --no-privileges --no-comments \
  ${EXCLUDE_ARGS[@]+"${EXCLUDE_ARGS[@]}"} \
  --no-publications --no-subscriptions --no-security-labels --no-tablespaces --format=plain > "$WORK/schema.sql" \
  || die "pg_dump failed (its own message is above); nothing was uploaded" 3

# --- the ledgers, explicit columns, one INSERT per line ------------------------------------------------------
# A function's body is a string, so pg_depend cannot say whether it uses an excluded schema. So its name may not be in
# the dump AT ALL: as a whole word, in any case (an unquoted name folds), dot or no dot (a blank or a comment may stand
# before it, and a name in a literal or in a function's SET search_path has none). A table, column, enum value, path or
# comment in a body with that word is refused too. And no U&"..." or U&'...', and no E'...' with \x, \u, \U or an octal
# escape, which spell a name without its letters (E'...' with \\, \n and the like is how a backslash is printed).
# What this CANNOT see: a name a body puts together when it runs ('a' || 'b', chr(), format() over parts, a name read
# from a row, decode()), or spells with an escape in a plain '...' under its own standard_conforming_strings = off.
# `env LC_ALL=C`, never a bare `LC_ALL=C` inside $( ): bash 3.2 crashes at the next [[ =~ ]] after one (about 1 run in 20).
for s in $EXCLUDED_SCHEMAS; do
  n=$(env LC_ALL=C grep -ciE "(^|[^A-Za-z0-9_])$s([^A-Za-z0-9_]|\$)" "$WORK/schema.sql" || true)
  [[ "$n" =~ ^[0-9]+$ ]] || die "could not look for an excluded schema's name in the dump" 3
  [ "$n" = 0 ] || die "the dump names an excluded schema on $n lines; it cannot be left out" 3
done
if [ -n "$EXCLUDED_SCHEMAS" ]; then
  n=$(env LC_ALL=C grep -ciE "(^|[^A-Za-z0-9_])U&[\"']" "$WORK/schema.sql" || true)
  [ "$n" = 0 ] || die "the dump has a U& name or string on $n lines, which could spell an excluded schema's name" 3
  # one line of it all: such a string may go over a line's end
  env LC_ALL=C tr '\n' ' ' < "$WORK/schema.sql" > "$WORK/one_line"
  n=$(env LC_ALL=C grep -cE "(^|[^A-Za-z0-9_])[Ee]'([^'\\\\]|''|\\\\[^xuU0-7])*\\\\[xuU0-7]" "$WORK/one_line" || true)
  [ "$n" = 0 ] || die "the dump has an E'' string with a character escape, which could spell an excluded schema's name" 3
  rm -f "$WORK/one_line"
fi
# a relation of a ledger's name that is no ledger (a view, or applied_at without a time zone) is not left out: it stops
LEDGERS=$(query "select coalesce(string_agg(case when c.relkind = 'r' and exists (select 1 from pg_catalog.pg_attribute a
      where a.attrelid = c.oid and a.attname = 'applied_at' and not a.attisdropped and a.atttypid = 'timestamptz'::regtype)
    then c.relname::text else 'odd' end, ' ' order by c.relname), '') from pg_catalog.pg_class c
  join pg_catalog.pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public'
  and c.relname in ('startup_sql_migrations', 'schema_migrations')")
case " $LEDGERS " in *" odd "*) die "a migration ledger is not an ordinary table whose applied_at has a time zone" 3 ;; esac
: > "$WORK/ledgers.sql"
for t in $LEDGERS; do
  case "$t" in
    schema_migrations) q="select format('INSERT INTO public.schema_migrations (id, applied_at) VALUES (%L, %L);', id, applied_at) from public.schema_migrations order by id" ;;
    startup_sql_migrations) q="select format('INSERT INTO public.startup_sql_migrations (filename, checksum, applied_at) VALUES (%L, %L, %L);', filename, checksum, applied_at) from public.startup_sql_migrations order by filename" ;;
    *) die "unexpected ledger $t" ;;
  esac
  query "$q" >> "$WORK/ledgers.sql"
done
printf -- '-- sandbox ledger dump complete\n' >> "$WORK/ledgers.sql"

# --- the ledgers are not behind the floor ---------------------------------------------------------------------
HEADS=""
for t in $LEDGERS; do
  head=$(query "select count(*) || '@' || coalesce(to_char(max(applied_at) at time zone 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), '-') from public.$t")
  [[ "$head" =~ ^[0-9]+@([0-9T:Z-]{20}|-)$ ]] || die "could not read the head of $t" 3
  HEADS="$HEADS${HEADS:+;}$t=$head"
  [[ ";$LEDGER_FLOOR;" == *";$t="* ]] || die "the ledger floor does not name $t" 3
done
IFS=';' read -ra FLOORS <<< "$LEDGER_FLOOR"
for f in "${FLOORS[@]}"; do
  t="${f%%=*}"; want="${f#*=}"; have=""
  IFS=';' read -ra GOT <<< "$HEADS"
  for g in ${GOT[@]+"${GOT[@]}"}; do [ "${g%%=*}" = "$t" ] && have="${g#*=}"; done
  [ -n "$have" ] || die "the ledger $t is not there; the floor says it must be" 3
  # both timestamps are UTC to the second, so text order is time order; "-" (no row) is before all of them
  if [ "${have%%@*}" -lt "${want%%@*}" ] || [[ "${want#*@}" != "-" && ( "${have#*@}" == "-" || "${have#*@}" < "${want#*@}" ) ]]; then
    die "the ledger $t is behind the floor: this is not the live database, or an old copy of it" 3
  fi
done

check_files "$WORK/schema.sql" "$WORK/ledgers.sql"

# --- completeness: no fewer tables than the live source, kind by kind ------------------------------------------
# pg_dump writes a permanent table (partitioned or a partition too) as `CREATE TABLE` and an UNLOGGED one as
# `CREATE UNLOGGED TABLE`; it never dumps a TEMP one (another session's, and pg_temp is not dumped). The live side
# is the same set as before (information_schema's base tables outside the excluded schemas) split by
# pg_class.relpersistence, so each kind is counted on both sides: an extra table of one kind never covers a
# missing one of the other.
DUMPED_P=$(env LC_ALL=C grep -c '^CREATE TABLE ' "$WORK/schema.sql" || true)
DUMPED_U=$(env LC_ALL=C grep -c '^CREATE UNLOGGED TABLE ' "$WORK/schema.sql" || true)
LIVE_PU=$(query "select (count(*) filter (where c.relpersistence = 'p'))::pg_catalog.text || ' '
    || (count(*) filter (where c.relpersistence = 'u'))::pg_catalog.text || ' ' || count(*)::pg_catalog.text
  from information_schema.tables t
  join pg_catalog.pg_namespace n on n.nspname::pg_catalog.text = t.table_schema::pg_catalog.text
  join pg_catalog.pg_class c on c.relnamespace = n.oid and c.relname::pg_catalog.text = t.table_name::pg_catalog.text
  where t.table_schema not in ('pg_catalog','information_schema') and t.table_schema not like 'pg_toast%'
  and t.table_type='BASE TABLE'
  and t.table_schema::pg_catalog.text <> all (array[$(sql_list "$EXCLUDED_SCHEMAS")]::pg_catalog.text[])")
# "<permanent> <unlogged> <all>": all == the two, so no base table of a third kind goes uncounted
[[ "$LIVE_PU" =~ ^([0-9]+)\ ([0-9]+)\ ([0-9]+)$ ]] || die "could not count the source's tables" 3
LIVE_P=${BASH_REMATCH[1]}; LIVE_U=${BASH_REMATCH[2]}
LIVE=$((10#$LIVE_P + 10#$LIVE_U))
[ "$LIVE" = "$((10#${BASH_REMATCH[3]}))" ] || die "could not count the source's tables (a base table that is neither permanent nor unlogged)" 3
[ "$LIVE" -ge 1 ] || die "could not count the source's tables" 3  # none is not a count either
[ "$DUMPED_P" -ge "$LIVE_P" ] && [ "$DUMPED_U" -ge "$LIVE_U" ] \
  || die "schema dump has fewer tables ($DUMPED_P permanent, $DUMPED_U unlogged) than the source ($LIVE_P permanent, $LIVE_U unlogged)" 3
DUMPED=$((DUMPED_P + DUMPED_U))
LEDGER_ROWS=$(env LC_ALL=C grep -c '^INSERT INTO ' "$WORK/ledgers.sql" || true)

must_be_the_source   # again: every query above and the dump itself went where this one goes

gzip -n -9 "$WORK/schema.sql"; gzip -n -9 "$WORK/ledgers.sql"
sha256() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | awk '{print $1}'; }
SHA_S=$(sha256 "$WORK/schema.sql.gz")
SHA_L=$(sha256 "$WORK/ledgers.sql.gz")
printf '%s' "$EXPECT_DATABASE" > "$WORK/name"; SOURCE_SHA=$(sha256 "$WORK/name")
printf '%s' "$EXCLUDED_NAMES" > "$WORK/name"; EXCLUDED_SHA=$(sha256 "$WORK/name"); rm -f "$WORK/name"
cat > "$WORK/_MANIFEST.json" <<EOF
{"format_version": 2, "kind": "schema", "stamp": "$STAMP",
 "exported_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
 "pg_dump_version": "$PG_DUMP_VERSION", "server_version_num": $SERVER_NUM,
 "tables_in_dump": $DUMPED, "tables_live": $LIVE, "ledger_tables": "$LEDGERS", "ledger_rows": $LEDGER_ROWS,
 "ledger_heads": "$HEADS", "source_database_sha256": "$SOURCE_SHA", "excluded_schemas_sha256": "$EXCLUDED_SHA",
 "files": {"schema": {"file": "$STAMP/schema.sql.gz", "sha256": "$SHA_S"},
           "ledgers": {"file": "$STAMP/ledgers.sql.gz", "sha256": "$SHA_L"}}}
EOF

put() {  # put <local file> <object name relative to the prefix>
  [[ "$2" =~ ^[A-Za-z0-9._/-]+$ ]] || die "object name $2 has characters outside [A-Za-z0-9._/-]"
  if [ "$MODE" = local ]; then
    mkdir -p "$SCHEMA_DUMP_LOCAL_OUT_DIR/$(dirname "$2")"
    [ ! -e "$SCHEMA_DUMP_LOCAL_OUT_DIR/$2" ] || die "$2 already exists; a dump never overwrites"
    cp "$1" "$SCHEMA_DUMP_LOCAL_OUT_DIR/$2"
    return
  fi
  local name="${PREFIX:+$PREFIX/}$2" code
  # The bearer token goes in a 0600 header file read with -H @file, never on argv.
  ( umask 077; printf 'Authorization: Bearer %s\n' "$(curl -fsS -H 'Metadata-Flavor: Google' \
      'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token' \
      | sed -E 's/.*"access_token" *: *"([^"]+)".*/\1/')" > "$WORK/auth.h" )
  code=$(curl -sS -o /dev/null -w '%{http_code}' -X POST --data-binary "@$1" -H @"$WORK/auth.h" \
    -H 'Content-Type: application/octet-stream' \
    "https://storage.googleapis.com/upload/storage/v1/b/$BUCKET/o?uploadType=media&ifGenerationMatch=0&name=${name//\//%2F}")
  rm -f "$WORK/auth.h"
  [ "$code" = 200 ] || die "upload of $2 answered HTTP $code" 4
}
put "$WORK/schema.sql.gz" "$STAMP/schema.sql.gz"
put "$WORK/ledgers.sql.gz" "$STAMP/ledgers.sql.gz"
put "$WORK/_MANIFEST.json" "$STAMP/_MANIFEST.json"
echo "dump_prod_schema DONE stamp=$STAMP tables=$DUMPED live=$LIVE ledger_rows=$LEDGER_ROWS dest=$WHERE"
if [ "$WHERE" = hold ]; then
  echo "dump_prod_schema HELD in gs://$BUCKET/${PREFIX:+$PREFIX/}$STAMP/: nothing reaches the sandbox until it is read and promoted"
fi
