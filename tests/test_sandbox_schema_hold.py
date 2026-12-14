"""The first schema dump's HOLD (RUNBOOK 10a-hold, 10a-prod): written in prod, read, and only then copied into the drop.

Driven end to end without a network: the dump script runs on the fake pg_dump/psql of test_sandbox_schema_dump_script,
plus a fake `curl` that stands in for the metadata server and GCS's create-only upload, and a fake `timeout`. Its
uploads land in a local directory per bucket; a fake gcloud fetches from the hold's directory and records the
promote's uploads into the drop's.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_sandbox_infra import _sandbox_local_config  # noqa: F401 - autouse: config.sh's private ranges
from tests.test_sandbox_schema_dump_script import GOOD_SCHEMA, STAMP, harness  # noqa: F401 - the dump's fakes

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = ROOT / "infra/gcp/sandbox"
DUMP = ROOT / "scripts/sandbox/dump_prod_schema.sh"
HOLD = "pivota-prod-sandbox-schema-hold"
DROP = "pivota-sandbox-catalog-drop"
EXPORT_SA = "sa-sandbox-export@pivota-prod.iam.gserviceaccount.com"
DUMP_IMG = "us-west1-docker.pkg.dev/pivota-shared/pivota/sandbox-schema-dump@sha256:" + "c" * 64
DUMP_DB, DUMP_FLOOR = "live_db-1:app.login@x", "schema_migrations=71@2026-01-01T00:00:00Z;startup_sql_migrations=2@2026-01-02T00:00:00Z"

FAKE_TIMEOUT = """#!/usr/bin/env bash
shift; shift   # --signal=TERM <seconds>
exec "$@"
"""
# The metadata server answers a token; an upload is GCS's media upload with ifGenerationMatch=0 (create-only: an
# object that exists answers 412). Every call is logged, the token never.
FAKE_CURL = """#!%s
import os, sys, shutil, urllib.parse
a = sys.argv[1:]
url = a[-1]
if "metadata.google.internal" in url:
    print('{"access_token": "tok-x", "expires_in": 3599}'); sys.exit(0)
src = next(x[1:] for i, x in enumerate(a) if i and a[i - 1] == "--data-binary")
u = urllib.parse.urlparse(url)
bucket = u.path.split("/b/", 1)[1].split("/", 1)[0]
q = urllib.parse.parse_qs(u.query)
name = q["name"][0]
open(os.path.join(os.environ["FAKE_GCS"], "uploads.log"), "a").write("%%s %%s %%s\\n" %% (bucket, name, q.get("ifGenerationMatch", ["-"])[0]))
dest = os.path.join(os.environ["FAKE_GCS"], bucket, name)
if os.path.exists(dest) and q.get("ifGenerationMatch") == ["0"]:
    print("412", end=""); sys.exit(0)
os.makedirs(os.path.dirname(dest), exist_ok=True)
shutil.copyfile(src, dest)
print("200", end="")
""" % sys.executable


@pytest.fixture
def gcs(harness, tmp_path):  # noqa: F811 - the dump harness, plus curl and timeout
    bin_dir = tmp_path / "bin"
    for name, body in (("curl", FAKE_CURL), ("timeout", FAKE_TIMEOUT)):
        p = bin_dir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    root = tmp_path / "gcs"
    root.mkdir()

    def dump(dest, **env):
        return harness(SCHEMA_DUMP_LOCAL_OUT_DIR="", SANDBOX_SCHEMA_GCS_URI=dest, FAKE_GCS=str(root), **env)

    dump.root = root
    return dump


# ------------------------------------------------------------------------------------------------- one name, pinned
def test_the_hold_bucket_is_one_pinned_name():
    cfg = (SANDBOX / "config.sh").read_text()
    assert re.findall(r'(?m)^HOLD_BUCKET="([^"$]+)"$', cfg) == [HOLD]   # a literal, not derived from SANDBOX_PROJECT
    assert re.findall(r'(?m)^SCHEMA_HOLD_BUCKET="([^"$]+)"', DUMP.read_text()) == [HOLD]
    assert HOLD != DROP and "HOLD_BUCKET:-" not in cfg


# ------------------------------------------------------------------------------------------------- the dump script
@pytest.mark.parametrize("bucket", [HOLD + "2", "x" + HOLD, HOLD[:-1], "pivota-prod-sandbox-schema-drop"])
def test_the_dump_refuses_a_bucket_that_only_looks_like_the_hold(gcs, bucket):
    done = gcs("gs://%s/schema" % bucket)
    assert done.returncode == 2 and "must name the sandbox drop bucket or prod's hold bucket" in done.stderr
    assert not (gcs.root / "uploads.log").exists()


@pytest.mark.parametrize("bucket,where", [(HOLD, "hold"), (DROP, "drop")])
def test_the_dump_writes_create_only_to_the_bucket_it_was_given(gcs, bucket, where):
    done = gcs("gs://%s/schema" % bucket)
    assert done.returncode == 0, done.stderr
    log = (gcs.root / "uploads.log").read_text().split("\n")[:-1]
    assert log == ["%s schema/%s/%s 0" % (bucket, STAMP, f) for f in ("schema.sql.gz", "ledgers.sql.gz", "_MANIFEST.json")]
    assert ("dest=%s" % where) in done.stdout
    assert ("HELD in gs://%s/schema/%s/" % (HOLD, STAMP) in done.stdout) == (where == "hold")
    assert "tok-x" not in done.stdout + done.stderr


def test_a_held_stamp_is_never_overwritten(gcs):
    assert gcs("gs://%s/schema" % HOLD).returncode == 0
    again = gcs("gs://%s/schema" % HOLD)
    assert again.returncode == 4 and "answered HTTP 412" in again.stderr


# ------------------------------------------------------------------------------------------------- the launcher
def _launch(tmp_path, *args):
    log = tmp_path / "calls.jsonl"
    fake = tmp_path / "gcloud"
    fake.write_text(f"#!{sys.executable}\nimport json, sys\nopen({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
    fake.chmod(0o755)
    env = {**os.environ, "GCLOUD": str(fake), "APPLY": "1"}
    res = subprocess.run(["bash", str(SANDBOX / "schema_dump_prod.sh"), DUMP_IMG, DUMP_DB, DUMP_FLOOR, "none", *args],
                         env=env, capture_output=True, text=True, timeout=60)
    return res, [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.parametrize("where,uri", [("hold", "gs://%s/schema" % HOLD), ("drop", "gs://%s/schema" % DROP)])
def test_the_launcher_sends_the_dump_where_its_fifth_argument_says(tmp_path, where, uri):
    res, calls = _launch(tmp_path, where)
    assert res.returncode == 0, res.stderr
    deploy = next(c for c in calls if "deploy" in c)
    env = dict(kv.split("=", 1) for kv in deploy[deploy.index("--set-env-vars") + 1].split(","))
    assert env["SANDBOX_SCHEMA_GCS_URI"] == uri
    assert ("HELD: nothing reaches the sandbox" in res.stdout) == (where == "hold")


@pytest.mark.parametrize("args", [[], [""], ["Hold"], ["held"], ["drop "], ["hold", "drop"], ["hold", "x"]])
def test_the_launcher_has_no_default_destination(tmp_path, args):
    res, calls = _launch(tmp_path, *args)
    assert res.returncode == 2 and calls == [], res.stdout + res.stderr


# ------------------------------------------------------------------------------------------------- the hold's infra
def _hold_gcloud(tmp_path, scenario="ok"):
    """A stateful fake pivota-prod: the operator, the export SA, and the hold bucket's settings and IAM policy."""
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"bucket": None}))
    log = tmp_path / "calls.jsonl"
    fake = tmp_path / "gcloud"
    fake.write_text(f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]
open({str(log)!r}, "a").write(json.dumps(a) + "\\n")
st = json.load(open({str(state)!r}))
sc = {scenario!r}
def has(*w): return all(x in a for x in w)
def save(): json.dump(st, open({str(state)!r}, "w"))
DEFAULT = [{{"role": "roles/storage.legacyBucketOwner", "members": ["projectEditor:pivota-prod", "projectOwner:pivota-prod"]}},
           {{"role": "roles/storage.legacyBucketReader", "members": ["projectViewer:pivota-prod"]}},
           {{"role": "roles/storage.legacyObjectOwner", "members": ["projectEditor:pivota-prod", "projectOwner:pivota-prod"]}},
           {{"role": "roles/storage.legacyObjectReader", "members": ["projectViewer:pivota-prod"]}}]
if has("config", "get-value", "account"):
    print("Ops@Example.com"); sys.exit(0)
if has("projects", "get-iam-policy", "pivota-prod"):
    m = "user:someone@example.com" if sc == "not-owner" else "user:ops@example.com"
    print(json.dumps({{"bindings": [{{"role": "roles/owner", "members": [m]}},
                                    {{"role": "roles/editor", "members": ["user:ops@example.com"]}}]}})); sys.exit(0)
if has("projects", "describe", "pivota-prod"):
    print("111111111111"); sys.exit(0)
if has("iam", "service-accounts", "describe"):
    sys.exit(1 if sc == "no-sa" else 0)
if has("buckets", "create"):
    if st["bucket"] is not None: sys.exit(1)
    st["bucket"] = {{"projectNumber": "111111111111", "location": "US-WEST1",
                    "iamConfiguration": {{"uniformBucketLevelAccess": {{"enabled": True}}, "publicAccessPrevention": "enforced"}},
                    "softDeletePolicy": {{"retentionDurationSeconds": "0"}}, "policy": DEFAULT}}
    save(); sys.exit(0)
if has("buckets", "describe"):
    if sc == "foreign": st["bucket"] = {{"projectNumber": "999999999999", "policy": []}}; save()
    if st["bucket"] is None: sys.exit(1)
    b = {{k: v for k, v in st["bucket"].items() if k != "policy"}}
    if sc == "soft-delete-on": b["softDeletePolicy"] = {{"retentionDurationSeconds": "604800"}}
    print(json.dumps(b)); sys.exit(0)
if has("buckets", "update"):
    lc = json.load(open(next(x.split("=", 1)[1] for x in a if x.startswith("--lifecycle-file="))))
    st["bucket"]["lifecycle"] = lc; save(); sys.exit(0)
if has("buckets", "add-iam-policy-binding"):
    m = next(x.split("=", 1)[1] for x in a if x.startswith("--member=")); r = next(x.split("=", 1)[1] for x in a if x.startswith("--role="))
    st["bucket"]["policy"].append({{"role": r, "members": [m]}}); save(); sys.exit(0)
if has("buckets", "remove-iam-policy-binding"):
    m = next(x.split("=", 1)[1] for x in a if x.startswith("--member=")); r = next(x.split("=", 1)[1] for x in a if x.startswith("--role="))
    if sc == "viewer-stays" and m.startswith("projectViewer"): sys.exit(0)
    for b in st["bucket"]["policy"]:
        if b["role"] == r and m in b["members"]: b["members"].remove(m)
    st["bucket"]["policy"] = [b for b in st["bucket"]["policy"] if b["members"]]; save(); sys.exit(0)
if has("buckets", "get-iam-policy"):
    print(json.dumps({{"bindings": st["bucket"]["policy"]}})); sys.exit(0)
sys.exit(1)
""")
    fake.chmod(0o755)
    return fake, log, state


def _setup(tmp_path, scenario="ok", apply=True):
    fake, log, state = _hold_gcloud(tmp_path, scenario)
    env = {**os.environ, "GCLOUD": str(fake)}
    env.pop("APPLY", None)
    if apply:
        env["APPLY"] = "1"
    res = subprocess.run(["bash", str(SANDBOX / "setup_schema_hold.sh")], env=env, capture_output=True, text=True, timeout=60)
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return res, calls, json.loads(state.read_text())


CHANGES = ("create", "update", "add-iam-policy-binding", "remove-iam-policy-binding")


def _changes(calls):
    return [c for c in calls if any(v in c for v in CHANGES)]


def test_the_hold_dry_run_calls_nothing_and_prints_the_plan(tmp_path):
    res, calls, _ = _setup(tmp_path, apply=False)
    assert res.returncode == 0, res.stderr
    assert calls == []   # not even a read on prod
    out = res.stdout + res.stderr
    assert "dry run (APPLY=0): nothing will be read or changed in pivota-prod" in out
    for want in ("buckets create gs://%s --project pivota-prod --location=us-west1 --uniform-bucket-level-access "
                 "--public-access-prevention --default-storage-class=STANDARD --soft-delete-duration=0" % HOLD,
                 "--member=serviceAccount:%s --role=roles/storage.objectCreator" % EXPORT_SA,
                 "--member=projectViewer:pivota-prod --role=roles/storage.legacyObjectReader",
                 "--member=projectEditor:pivota-prod --role=roles/storage.legacyObjectOwner"):
        assert want in out, want


def test_the_hold_is_created_owner_read_and_create_only_for_the_dump(tmp_path):
    res, calls, st = _setup(tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert all("--project" in c and c[c.index("--project") + 1] == "pivota-prod" for c in _changes(calls))
    pairs = sorted((b["role"], m) for b in st["bucket"]["policy"] for m in b["members"])
    assert pairs == [("roles/storage.legacyBucketOwner", "projectOwner:pivota-prod"),
                     ("roles/storage.legacyObjectOwner", "projectOwner:pivota-prod"),
                     ("roles/storage.objectCreator", "serviceAccount:" + EXPORT_SA)]
    assert st["bucket"]["lifecycle"] == {"rule": [{"action": {"type": "Delete"}, "condition": {"age": 7}}]}
    assert any("--clear-soft-delete" in c for c in calls if "update" in c)
    assert "read back: the policy is exactly the hold's" in res.stdout


def test_a_rerun_on_the_finished_hold_changes_nothing_it_should_not(tmp_path):
    res, _, _ = _setup(tmp_path)
    assert res.returncode == 0
    fake = tmp_path / "gcloud"
    env = {**os.environ, "GCLOUD": str(fake), "APPLY": "1"}
    again = subprocess.run(["bash", str(SANDBOX / "setup_schema_hold.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert again.returncode == 0, again.stderr


@pytest.mark.parametrize("scenario,why", [("not-owner", "is not a project Owner of pivota-prod"),
                                          ("no-sa", "does not exist"),
                                          ("foreign", "belongs to project number 999999999999")])
def test_the_hold_refuses_before_any_change(tmp_path, scenario, why):
    res, calls, _ = _setup(tmp_path, scenario)
    assert res.returncode == 1 and why in res.stderr, res.stdout + res.stderr
    assert _changes(calls) == []


@pytest.mark.parametrize("scenario,why", [("viewer-stays", "is not exactly the hold's"), ("soft-delete-on", "soft delete")])
def test_the_hold_read_back_fails_on_anything_but_the_hold(tmp_path, scenario, why):
    res, _, _ = _setup(tmp_path, scenario)
    assert res.returncode == 1 and why in res.stderr, res.stdout + res.stderr


def test_the_hold_takes_no_arguments(tmp_path):
    fake, log, _ = _hold_gcloud(tmp_path)
    res = subprocess.run(["bash", str(SANDBOX / "setup_schema_hold.sh"), "gs://other"], env={**os.environ, "GCLOUD": str(fake)},
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 2 and not log.exists()


# ------------------------------------------------------------------------------------------------- fetch + promote
def _promote_gcloud(tmp_path, gcs_root):
    """Fetch copies from the fake hold; promote's create-only uploads go to the fake drop (412 if the object exists)."""
    log = tmp_path / "pcalls.jsonl"
    fake = tmp_path / "pgcloud"
    fake.write_text(f"""#!{sys.executable}
import json, os, shutil, sys
a = sys.argv[1:]
open({str(log)!r}, "a").write(json.dumps(a) + "\\n")
root = {str(gcs_root)!r}
args = [x for x in a[2:] if not x.startswith("--") and x not in ("pivota-prod", "pivota-sandbox")]
*src, dest = args
for s in src:
    if s.startswith("gs://"):
        shutil.copyfile(os.path.join(root, s[5:]), os.path.join(dest, os.path.basename(s)))
    else:
        d = os.path.join(root, dest[5:])
        if os.path.exists(d) and "--if-generation-match=0" in a:
            sys.exit(1)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copyfile(s, d)
""")
    fake.chmod(0o755)
    return fake, log


def _promote(fake, *args, apply=True):
    env = {**os.environ, "GCLOUD": str(fake)}
    env.pop("APPLY", None)
    if apply:
        env["APPLY"] = "1"
    return subprocess.run(["bash", str(SANDBOX / "schema_hold_promote.sh"), *args], env=env, capture_output=True, text=True, timeout=60)


@pytest.fixture
def held(gcs, tmp_path):
    assert gcs("gs://%s/schema" % HOLD).returncode == 0
    fake, log = _promote_gcloud(tmp_path, gcs.root)
    d = tmp_path / "read"
    res = _promote(fake, "fetch", STAMP, str(d))
    assert res.returncode == 0, res.stdout + res.stderr
    line = next(x for x in res.stdout.splitlines() if " promote " in x)
    s, l, m = line.split()[-3:]
    return {"fake": fake, "log": log, "dir": d, "s": s, "l": l, "m": m, "root": gcs.root, "out": res.stdout}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_fetch_reads_one_held_dump_into_a_new_dir_and_unpacks_it_for_the_read(held):
    d = held["dir"]
    assert sorted(p.name for p in d.iterdir()) == ["_MANIFEST.json", "ledgers.sql", "ledgers.sql.gz", "schema.sql", "schema.sql.gz"]
    assert (d / "schema.sql").read_text() == GOOD_SCHEMA and held["s"] == _sha(d / "schema.sql.gz")
    assert oct(d.stat().st_mode & 0o777) == "0o700"
    calls = [json.loads(x) for x in held["log"].read_text().splitlines()]
    assert len(calls) == 1 and calls[0][:3] == ["storage", "cp", "--do-not-decompress"]
    assert calls[0][-2:] == ["--project", "pivota-prod"]
    assert "READ %s/schema.sql" % d in held["out"]


def test_fetch_dry_run_reads_nothing_and_fetch_never_reuses_a_dir(held, tmp_path):
    res = _promote(held["fake"], "fetch", STAMP, str(tmp_path / "new"), apply=False)
    assert res.returncode == 0 and "[dry-run]" in res.stderr and not (tmp_path / "new").exists()
    assert len(held["log"].read_text().splitlines()) == 1   # the fixture's own fetch only
    res = _promote(held["fake"], "fetch", STAMP, str(held["dir"]))
    assert res.returncode == 2 and "exists" in res.stderr


def test_promote_copies_exactly_the_read_bytes_create_only_manifest_last(held):
    res = _promote(held["fake"], "promote", STAMP, str(held["dir"]), held["s"], held["l"], held["m"])
    assert res.returncode == 0, res.stdout + res.stderr
    ups = [json.loads(x) for x in held["log"].read_text().splitlines()][1:]
    assert [u[-3].rsplit("/", 1)[1] for u in ups] == ["schema.sql.gz", "ledgers.sql.gz", "_MANIFEST.json"]
    assert all("--if-generation-match=0" in u and u[-2:] == ["--project", "pivota-sandbox"] for u in ups)
    for f in ("schema.sql.gz", "ledgers.sql.gz", "_MANIFEST.json"):
        assert (held["root"] / DROP / "schema" / STAMP / f).read_bytes() == (held["root"] / HOLD / "schema" / STAMP / f).read_bytes()
    again = _promote(held["fake"], "promote", STAMP, str(held["dir"]), held["s"], held["l"], held["m"])
    assert again.returncode != 0   # the drop's objects exist: create-only refuses


def test_promote_dry_run_checks_the_files_and_uploads_nothing(held):
    res = _promote(held["fake"], "promote", STAMP, str(held["dir"]), held["s"], held["l"], held["m"], apply=False)
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("[dry-run]") == 3 and "--if-generation-match=0" in res.stderr
    assert not (held["root"] / DROP).exists()


def test_an_edited_unpacked_copy_does_not_change_what_is_promoted(held):
    (held["dir"] / "schema.sql").write_text("GRANT ALL ON a TO b;\n")
    res = _promote(held["fake"], "promote", STAMP, str(held["dir"]), held["s"], held["l"], held["m"])
    assert res.returncode == 0, res.stderr
    assert gzip.decompress((held["root"] / DROP / "schema" / STAMP / "schema.sql.gz").read_bytes()).decode() == GOOD_SCHEMA


def _rewrite(held, schema=None, manifest=None):
    d = held["dir"]
    if schema is not None:
        (d / "schema.sql.gz").write_bytes(gzip.compress(schema.encode()))
    m = json.loads((d / "_MANIFEST.json").read_text())
    if schema is not None:
        m["files"]["schema"]["sha256"] = _sha(d / "schema.sql.gz")
    if manifest:
        manifest(m)
    (d / "_MANIFEST.json").write_text(json.dumps(m))
    return _sha(d / "schema.sql.gz"), _sha(d / "_MANIFEST.json")


def test_promote_refuses_bytes_other_than_the_approved_ones(held):
    s, m = _rewrite(held, schema=GOOD_SCHEMA.replace("public.b", "public.c"))
    res = _promote(held["fake"], "promote", STAMP, str(held["dir"]), held["s"], held["l"], m)   # the approved schema hash
    assert res.returncode == 3 and "schema.sql.gz is not the file with sha256" in res.stderr
    assert s != held["s"] and not (held["root"] / DROP).exists()


@pytest.mark.parametrize("key,value", [("tables_in_dump", 999), ("tables_live", 1), ("ledger_rows", 0),
                                       ("ledger_heads", "schema_migrations=9@2027-01-01T00:00:00Z")])
def test_promote_refuses_a_manifest_other_than_the_approved_one(held, key, value):
    """The apply checks its counts against the manifest, so the manifest is read and approved by its hash too."""
    _, m = _rewrite(held, manifest=lambda doc: doc.update({key: value}))   # still names the approved files
    res = _promote(held["fake"], "promote", STAMP, str(held["dir"]), held["s"], held["l"], held["m"])
    assert res.returncode == 3 and "_MANIFEST.json is not the file with sha256" in res.stderr
    assert m != held["m"] and not (held["root"] / DROP).exists()


def test_promote_refuses_ledgers_other_than_the_approved_ones(held):
    d = held["dir"]
    rows = gzip.decompress((d / "ledgers.sql.gz").read_bytes()).decode()
    (d / "ledgers.sql.gz").write_bytes(gzip.compress(rows.replace("001_taxonomy.sql", "002_other.sql").encode()))
    res = _promote(held["fake"], "promote", STAMP, str(d), held["s"], held["l"], held["m"])   # the manifest still names the approved hash
    assert res.returncode == 3 and "ledgers.sql.gz is not the file with sha256" in res.stderr
    assert not (held["root"] / DROP).exists()


@pytest.mark.parametrize("edit,why", [
    (lambda m: m.update(stamp="20261125T2301Z"), "stamp"),
    (lambda m: m.update(kind="catalog"), "kind"),
    (lambda m: m.update(format_version=1), "format_version"),
    (lambda m: m["files"]["ledgers"].update(sha256="0" * 64), "files"),
    (lambda m: m["files"]["schema"].update(file="other/schema.sql.gz"), "files"),
])
def test_promote_refuses_a_manifest_that_does_not_name_the_approved_files(held, edit, why):
    _, m = _rewrite(held, manifest=edit)
    res = _promote(held["fake"], "promote", STAMP, str(held["dir"]), held["s"], held["l"], m)   # a manifest the reader approved
    assert res.returncode == 3 and why in res.stderr and not (held["root"] / DROP).exists()


def test_promote_takes_plain_files_only(held, tmp_path):
    d = held["dir"]
    (tmp_path / "elsewhere.gz").write_bytes((d / "schema.sql.gz").read_bytes())
    (d / "schema.sql.gz").unlink()
    (d / "schema.sql.gz").symlink_to(tmp_path / "elsewhere.gz")
    res = _promote(held["fake"], "promote", STAMP, str(d), held["s"], held["l"], held["m"])
    assert res.returncode == 3 and "not a plain file" in res.stderr and not (held["root"] / DROP).exists()


def test_promote_runs_the_dumps_refusals_on_what_the_gz_holds(held):
    s, m = _rewrite(held, schema=GOOD_SCHEMA.replace("\\unrestrict k1", "GRANT ALL ON a TO b;\n\\unrestrict k1"))
    res = _promote(held["fake"], "promote", STAMP, str(held["dir"]), s, held["l"], m)   # consistent hashes, bad content
    assert res.returncode == 3 and "refusals fail" in res.stderr and not (held["root"] / DROP).exists()


Z = "0" * 64


@pytest.mark.parametrize("args", [["promote", STAMP, "D", "x" * 64, Z, Z], ["promote", STAMP, "D", Z, "0" * 63, Z],
                                  ["promote", STAMP, "D", Z, Z, "0" * 65], ["promote", STAMP, "D", Z, Z],
                                  ["promote", STAMP, "D", Z, Z, Z, Z], ["promote", "now", "D", Z, Z, Z],
                                  ["fetch", STAMP], ["push", STAMP, "D"]])
def test_promote_wants_its_arguments_whole(tmp_path, args):
    fake, log = _promote_gcloud(tmp_path, tmp_path)
    res = _promote(fake, *[str(tmp_path) if a == "D" else a for a in args])   # a directory that exists
    assert res.returncode == 2 and not log.exists(), res.stderr


# ------------------------------------------------------------------------------------------------- the runbook
def test_the_runbook_holds_the_first_dump_and_names_no_owed_script():
    rb = (SANDBOX / "RUNBOOK.md").read_text()
    assert "is not run before it lands" not in rb and "come from sandbox-backend's revised script" not in rb
    assert "infra/gcp/sandbox/setup_schema_hold.sh" in rb and "schema_hold_promote.sh fetch" in rb
    assert "schema_hold_promote.sh promote" in rb
    first = re.findall(r"APPLY=1 infra/gcp/sandbox/schema_dump_prod\.sh .*", rb)
    assert first and all(line.split("#")[0].rstrip().endswith(" hold") or " drop" in line for line in first)
    assert any(line.split("#")[0].rstrip().endswith(" hold") for line in first)


# ------------------------------------------------------------------------------------------------- on the operator's Mac
@pytest.mark.parametrize("shell", ["/bin/bash", "bash"])
def test_fetch_and_promote_run_on_the_operators_own_userland(gcs, tmp_path, shell):
    """fetch and promote run on the operator's machine: on macOS that is bash 3.2 at /bin/bash, BSD tools, no
    sha256sum and no coreutils timeout. With PATH cut to the system's own directories, the whole flow, the dump's
    `check` it runs included, must still work, under /bin/bash and under whichever bash PATH gives."""
    assert gcs("gs://%s/schema" % HOLD).returncode == 0
    fake, log = _promote_gcloud(tmp_path, gcs.root)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin" if shell == "/bin/bash" else os.environ["PATH"], "HOME": str(tmp_path),
           "GCLOUD": str(fake), "APPLY": "1", "SANDBOX_LOCAL_CONFIG": os.environ["SANDBOX_LOCAL_CONFIG"]}
    run = lambda *a: subprocess.run([shell, str(SANDBOX / "schema_hold_promote.sh"), *a], env=env, capture_output=True,
                                    text=True, timeout=60)
    d = tmp_path / "read"
    got = run("fetch", STAMP, str(d))
    assert got.returncode == 0, got.stdout + got.stderr
    s, l, m = next(x for x in got.stdout.splitlines() if " promote " in x).split()[-3:]
    done = run("promote", STAMP, str(d), s, l, m)
    assert done.returncode == 0, done.stdout + done.stderr
    for f in ("schema.sql.gz", "ledgers.sql.gz", "_MANIFEST.json"):
        assert (gcs.root / DROP / "schema" / STAMP / f).read_bytes() == (gcs.root / HOLD / "schema" / STAMP / f).read_bytes()
    # and the refusals really ran under this shell: bad content with consistent hashes is refused
    (d / "schema.sql.gz").write_bytes(gzip.compress(GOOD_SCHEMA.replace("\\unrestrict k1", "GRANT ALL ON a TO b;\n\\unrestrict k1").encode()))
    doc = json.loads((d / "_MANIFEST.json").read_text())
    doc["files"]["schema"]["sha256"] = _sha(d / "schema.sql.gz")
    (d / "_MANIFEST.json").write_text(json.dumps(doc))
    bad = run("promote", STAMP, str(d), _sha(d / "schema.sql.gz"), l, _sha(d / "_MANIFEST.json"))
    assert bad.returncode == 3 and "refusals fail" in bad.stderr, bad.stderr


# ------------------------------------------------------------------------------------------------- the dump image
def _hold_guard():
    df = (SANDBOX / "Dockerfile.schema-dump").read_text()
    m = re.search(r"^RUN (h=/usr/local/bin/dump_prod_schema\.sh .*?)\n(?!\s)", df, re.S | re.M)
    return re.sub(r"\\\n\s*", " ", m.group(1))   # Docker joins backslash-continued lines


LINE = 'SCHEMA_HOLD_BUCKET="%s"  # pinned\n' % HOLD
ARM = '    "$SCHEMA_HOLD_BUCKET") MODE=gcs; WHERE=hold ;;\n'


@pytest.mark.parametrize("script,ok", [
    (LINE + ARM, True),
    ('SCHEMA_HOLD_BUCKET="%s"\n' % HOLD + ARM, True),
    (ARM, False),                                                                  # sandbox-r1's script: no hold at all
    (LINE, False),                                                                 # the name, but not a destination
    (LINE.replace(HOLD, HOLD + "2") + ARM, False),                                 # another bucket
    (LINE.replace(HOLD, "x" + HOLD) + ARM, False),
    ("# " + LINE + ARM, False),                                                    # only in a comment
    ("  " + LINE + ARM, False),                                                    # not at column 0
    (LINE + 'SCHEMA_HOLD_BUCKET="other"\n' + ARM, False),                          # set twice
])
def test_the_image_build_refuses_a_dump_script_without_the_hold(tmp_path, script, ok):
    f = tmp_path / "dump.sh"
    f.write_text(script)
    guard = _hold_guard().replace("/usr/local/bin/dump_prod_schema.sh", str(f))
    assert (subprocess.run(["sh", "-c", guard], capture_output=True).returncode == 0) is ok


def test_the_image_guard_names_config_s_hold_and_passes_the_real_script():
    assert re.search(r'\^SCHEMA_HOLD_BUCKET="([^"]+)"', _hold_guard()).group(1) == HOLD
    guard = _hold_guard().replace("/usr/local/bin/dump_prod_schema.sh", str(DUMP))
    assert subprocess.run(["sh", "-c", guard], capture_output=True).returncode == 0
    r1 = subprocess.run(["git", "-C", str(ROOT), "show", "d4a1a3d2e:scripts/sandbox/dump_prod_schema.sh"], capture_output=True, text=True)
    if r1.returncode == 0:   # sandbox-r1's script (absent from a shallow clone): the guard refuses it
        old = Path(os.environ.get("TMPDIR", "/tmp")) / ("r1_dump_%d.sh" % os.getpid())
        old.write_text(r1.stdout)
        try:
            assert subprocess.run(["sh", "-c", _hold_guard().replace("/usr/local/bin/dump_prod_schema.sh", str(old))],
                                  capture_output=True).returncode != 0
        finally:
            old.unlink()


def test_the_runbook_says_the_image_must_have_the_hold():
    rb = (SANDBOX / "RUNBOOK.md").read_text()
    image = rb[rb.index("*10a-image (pivota-shared, own go).*"):rb.index("*10a-hold (**PROD**")]
    assert "any release cut after it qualifies" not in image
    assert "the schema hold" in image and "sandbox-r1's included" in image and "rebuild" in image
