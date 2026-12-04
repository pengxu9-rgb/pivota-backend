#!/usr/bin/env bash
# RUNBOOK 10a-prod, the human read: a held schema dump reaches the sandbox only through this script, and only as the
# exact bytes that were read.
#
#   APPLY=1 infra/gcp/sandbox/schema_hold_promote.sh fetch <stamp> <new dir>
#       (PROD read, a project Owner of pivota-prod) downloads gs://<HOLD_BUCKET>/schema/<stamp>/ into <new dir>,
#       checks the manifest's hashes and runs the dump's own refusals, then unpacks schema.sql and ledgers.sql for the
#       read and prints the three hashes that promote wants. A dry run prints the download and reads nothing.
#   [APPLY=1] infra/gcp/sandbox/schema_hold_promote.sh promote <stamp> <dir> <schema.sql.gz sha256> <ledgers.sql.gz sha256> <_MANIFEST.json sha256>
#       after the read, with the three hashes the reader approved (the manifest is read too: the sandbox apply checks
#       its counts against it): checks that <dir>'s three files ARE those bytes, that the manifest names the two
#       others, and the refusals again on what the .gz files hold (never the unpacked copies, which a
#       reader may have edited); then uploads the three files to gs://<DROP_BUCKET>/schema/<stamp>/, create-only
#       (--if-generation-match=0: an object that is already there is never replaced), the manifest LAST, so the
#       import never sees a stamp without both of its files. A dry run checks the files and prints the uploads.
#
# Nothing here reads the hold except fetch, nothing writes it, and nothing copies hold to drop server-side: what reaches
# the drop is what was downloaded, hashed and read. The held objects stay until the hold's 7-day lifecycle deletes them.
set -euo pipefail
# shellcheck source=infra/gcp/sandbox/config.sh
. "$(cd "$(dirname "$0")" && pwd)/config.sh"
PROD=pivota-prod
ROOT_DIR="$(cd "$HERE_SANDBOX/../../.." && pwd)"
DUMP_SCRIPT="$ROOT_DIR/scripts/sandbox/dump_prod_schema.sh"
usage(){ echo "usage: [APPLY=1] $0 fetch <stamp> <new dir> | promote <stamp> <dir> <schema.sql.gz sha256> <ledgers.sql.gz sha256> <_MANIFEST.json sha256>" >&2; exit 2; }
CMD="${1:-}"; STAMP="${2:-}"; DIR="${3:-}"
case "$CMD" in
  fetch) [ "$#" -eq 3 ] || usage ;;
  promote) [ "$#" -eq 6 ] || usage ;;
  *) usage ;;
esac
[[ "$STAMP" =~ ^[0-9]{8}T[0-9]{4}Z$ ]] || { echo "the stamp looks like YYYYmmddTHHMMZ, as the dump printed it" >&2; exit 2; }
[ -n "$DIR" ] || usage
FILES="schema.sql.gz ledgers.sql.gz _MANIFEST.json"
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT

sha256(){ if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | awk '{print $1}'; }

# verify <dir> <schema sha> <ledgers sha> <manifest sha>: the three files are there and hash to the three given, the
# manifest is this stamp's format-2 schema manifest naming exactly the two others and their hashes, and the dump's own
# refusals pass on what the .gz files hold. Exits 3 on any difference.
verify(){
  local d="$1" want_s="$2" want_l="$3" want_m="$4" f verdict
  for f in $FILES; do [ -f "$d/$f" ] && [ ! -L "$d/$f" ] || { echo "REFUSED: $d/$f is missing or not a plain file" >&2; exit 3; }; done
  [ "$(sha256 "$d/_MANIFEST.json")" = "$want_m" ] || { echo "REFUSED: _MANIFEST.json is not the file with sha256 $want_m" >&2; exit 3; }
  [ "$(sha256 "$d/schema.sql.gz")" = "$want_s" ] || { echo "REFUSED: schema.sql.gz is not the file with sha256 $want_s" >&2; exit 3; }
  [ "$(sha256 "$d/ledgers.sql.gz")" = "$want_l" ] || { echo "REFUSED: ledgers.sql.gz is not the file with sha256 $want_l" >&2; exit 3; }
  verdict=$(STAMP="$STAMP" S="$want_s" L="$want_l" python3 -I -c '
import json, os, sys
try:
    m = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    print("unreadable"); sys.exit()
st, s, l = os.environ["STAMP"], os.environ["S"], os.environ["L"]
want = {"schema": {"file": st + "/schema.sql.gz", "sha256": s}, "ledgers": {"file": st + "/ledgers.sql.gz", "sha256": l}}
bad = [k for k, ok in (("format_version", m.get("format_version") == 2), ("kind", m.get("kind") == "schema"),
                       ("stamp", m.get("stamp") == st), ("files", m.get("files") == want)) if not ok]
print(",".join(bad) or "ok")' "$d/_MANIFEST.json" 2>/dev/null || true)
  [ "$verdict" = ok ] || { echo "REFUSED: the manifest does not name this stamp and these two files (${verdict:-unreadable})" >&2; exit 3; }
  gzip -dc "$d/schema.sql.gz" > "$WORK/schema.sql" && gzip -dc "$d/ledgers.sql.gz" > "$WORK/ledgers.sql" \
    || { echo "REFUSED: a .gz file does not unpack" >&2; exit 3; }
  "$BASH" "$DUMP_SCRIPT" check "$WORK/schema.sql" "$WORK/ledgers.sql" >/dev/null || { echo "REFUSED: the dump's own refusals fail on what the .gz files hold" >&2; exit 3; }
  rm -f "$WORK/schema.sql" "$WORK/ledgers.sql"
}

if [ "$CMD" = fetch ]; then
  say "fetch held schema dump $STAMP from gs://$HOLD_BUCKET (project $PROD) into $DIR"
  [ ! -e "$DIR" ] || { echo "$DIR exists; fetch writes only into a new directory" >&2; exit 2; }
  src=(); for f in $FILES; do src+=("gs://$HOLD_BUCKET/schema/$STAMP/$f"); done
  if [ "$APPLY" != 1 ]; then
    echo "dry run (APPLY=0): nothing will be read in $PROD; the download is printed only"
    run "$GCLOUD" storage cp --do-not-decompress "${src[@]}" "$DIR/" --project "$PROD"
    exit 0
  fi
  echo "APPLY=1: reads ONE held dump from project $PROD"
  (umask 077; mkdir -p "$DIR")
  "$GCLOUD" storage cp --do-not-decompress "${src[@]}" "$DIR/" --project "$PROD"
  S=$(sha256 "$DIR/schema.sql.gz"); L=$(sha256 "$DIR/ledgers.sql.gz"); MF=$(sha256 "$DIR/_MANIFEST.json")
  verify "$DIR" "$S" "$L" "$MF"
  (umask 077; gzip -dc "$DIR/schema.sql.gz" > "$DIR/schema.sql"; gzip -dc "$DIR/ledgers.sql.gz" > "$DIR/ledgers.sql")
  echo "  fetched; the manifest's hashes and the dump's refusals pass. READ $DIR/schema.sql, $DIR/ledgers.sql and"
  echo "  $DIR/_MANIFEST.json now (and python -m jobs.sandbox_schema_apply check on the two .sql). Only if the read approves them:"
  printf '    APPLY=1 %q promote %q %q %q %q %q\n' "$0" "$STAMP" "$DIR" "$S" "$L" "$MF"
  exit 0
fi

# promote
WANT_S="${4:-}"; WANT_L="${5:-}"; WANT_M="${6:-}"
[[ "$WANT_S" =~ ^[0-9a-f]{64}$ && "$WANT_L" =~ ^[0-9a-f]{64}$ && "$WANT_M" =~ ^[0-9a-f]{64}$ ]] \
  || { echo "the last three arguments are the sha256 of schema.sql.gz, ledgers.sql.gz and _MANIFEST.json, as fetch printed them and the read approved" >&2; exit 2; }
say "promote held schema dump $STAMP -> gs://$DROP_BUCKET/schema/$STAMP/ (project $SANDBOX_PROJECT)"
mode_banner
[ -d "$DIR" ] || { echo "$DIR is not a directory (fetch writes it)" >&2; exit 2; }
verify "$DIR" "$WANT_S" "$WANT_L" "$WANT_M"
echo "  $DIR holds exactly the approved bytes, its manifest names them, and the refusals pass"
for f in schema.sql.gz ledgers.sql.gz _MANIFEST.json; do   # the manifest LAST
  run "$GCLOUD" storage cp --if-generation-match=0 --content-type=application/octet-stream "$DIR/$f" \
    "gs://$DROP_BUCKET/schema/$STAMP/$f" --project "$SANDBOX_PROJECT"
done
if [ "$APPLY" = 1 ]; then
  echo "  promoted: gs://$DROP_BUCKET/schema/$STAMP/ holds the approved dump (create-only; nothing was replaced)"
fi
