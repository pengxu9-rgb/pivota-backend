"""A disposable release with fake GitHub, Cloud Run, logging, and health. No credentials or network."""

import base64
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "release", Path(__file__).resolve().parents[1] / "scripts/merchpaz_release.py"
)
r = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(r)
SHA, HEAD, BASE = (c * 40 for c in "abc")
AGENT = "private_fixture"
ACTION = "preview"
DB_IMAGE = "us-west1-docker.pkg.dev/pivota-shared/pivota/backend@sha256:" + "1" * 64


def marker(action):
    return (
        json.dumps(
            {"action": action, "base": BASE, "trial": "original-20261226"}, separators=(",", ":")
        ).encode()
        + b"\n"
    )


def rev(name, data):
    fields = [{"name": k, "value": v} for k, v in data.items()]
    fields.append(
        {"name": "DATABASE_URL", "valueFrom": {"secretKeyRef": {"name": "DATABASE_URL", "key": "latest"}}}
    )
    return {
        "metadata": {"name": name, "annotations": {"network": "private"}},
        "spec": {"containers": [{"env": fields, "image": "example/image"}]},
        "status": {"conditions": [{"type": "Ready", "status": "True"}], "imageDigest": DB_IMAGE},
    }


class Release(unittest.TestCase):
    def setUp(self):
        self.env = {
            "MERCHPAZ_STARTED": "1000",
            "DEPLOY_SHA": SHA,
            "SOURCE_SHA": SHA,
            "SOURCE_EVENT": "push",
            "SOURCE_BEFORE": BASE,
            "SOURCE_BRANCH": "main",
            "SOURCE_REPO": r.REPO,
            "GITHUB_REPOSITORY": r.REPO,
            "GITHUB_SHA": SHA,
            "GITHUB_ACTIONS": "true",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_REF_PROTECTED": "true",
            "GITHUB_EVENT_NAME": r.EVENT,
            "SOURCE_ATTEMPT": "1",
            "GITHUB_RUN_ATTEMPT": "1",
        }
        self.mock(patch.dict(os.environ, self.env, clear=True))
        self.mock(patch.object(r.time, "sleep"))
        self.clock = self.mock(patch.object(r.time, "monotonic", return_value=1001))
        self.cutoff = 1000 + r.JOB_MINUTES * 60 - r.FINISH_SECONDS - r.ROLLBACK_SECONDS
        self.preflight = [{"insertId": "synthetic-probe"}]
        self.now = self.mock(patch.object(r.time, "time", return_value=r.START + 60))
        self.mock(patch.object(r, "run", side_effect=self.command))
        self.mock(patch.object(r, "api", side_effect=self.api))
        self.mock(patch.object(r, "describe", side_effect=self.read))
        self.mock(patch.object(subprocess, "run", side_effect=AssertionError("no external commands")))
        self.raw = self.mock(patch.object(Path, "read_bytes", return_value=marker(ACTION)))
        self.app_guards = r.REVIEWED
        self.mock(patch.object(r, "REVIEWED", {"guard": hashlib.sha256(marker(ACTION)).hexdigest()}))
        self.commit = {"sha": HEAD, "parents": [{"sha": BASE}], "commit": {"tree": {"sha": "tree"}}}
        repo = {"full_name": r.REPO}
        self.pr = {
            "head": {"repo": repo, "sha": HEAD},
            "base": {"repo": repo, "ref": "main"},
            "state": "closed",
            "merge_commit_sha": SHA,
            "merged_at": "now",
        }
        self.previous = "migrate-345" if ACTION == "preview" else None
        self.git_files = r.MARKER + "\0"
        self.gate = "GATE_OPEN"
        self.ready = True
        self.drift = False
        self.incomplete = False
        self.no_logs = False
        self.operations = []
        self.args = []
        self.commands = []
        self.routes = []
        self.live = {k: k + "-old" for k in ["web", "worker", "proof-issuer", "gateway"]}
        self.old = self.live[r.SERVICE]
        self.new = r.SERVICE + "-mz-" + SHA[:16]
        self.restored = r.SERVICE + "-mz-off-" + SHA[:16]
        self.traffic = {self.old: 100}
        self.logging_denied = False
        common = {
            "PIVOTA_COMMIT_SHA": SHA,
            "MCP_PURCHASE_AGENT_ID": AGENT,
            "MCP_PURCHASE_CLIENT_ID": "test",
            "MCP_PURCHASE_OAUTH_ENABLED": "1",
            "MCP_PURCHASE_ISSUER": "https://issuer.example",
        }
        self.revs = {n: rev(n, common) for n in self.live.values()}
        self.web = self.revs["web-old"] = rev(
            "web-old",
            {
                **common,
                "AGENPAZ_LIVE_ANY_ITEM_ANY_MARKET": "1",
                "AGENT_PURCHASE_LINK_PUBLIC_SHOPIFY_ENABLED": "1",
                "AGENPAS_INTERNAL_READ_ENABLED": "true",
                "MCP_OAUTH_AS_ENABLED": "1",
                "MCP_OAUTH_AS_ISSUER": "https://issuer.example/",
            },
        )
        self.gw = self.revs["gateway-old"] = rev(
            "gateway-old",
            {
                **common,
                r.HOST + "AGENT_IDS": AGENT,
                "MCP_OAUTH_ENABLED": "1",
                "MCP_CATALOG_OAUTH_TESTERS_ONLY": "1",
                "MCP_CATALOG_OAUTH_CLIENT_IDS": "test",
                "MCP_CATALOG_TESTERS_JSON": json.dumps([["d" * 64, r.START, r.END, True]]),
            },
        )
        self.revs[r.ORIGINAL] = deepcopy(self.gw)
        self.revs[r.ORIGINAL]["metadata"]["name"] = r.ORIGINAL

    def mock(self, item):
        self.addCleanup(item.stop)
        return item.start()

    def api(self, path):
        if path.startswith("contents/"):
            return {
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(marker(self.previous)).decode(),
            }
        return {
            "branches/main": {"name": "main", "protected": True, "commit": {"sha": SHA}},
            "commits/" + SHA + "/pulls": [self.pr],
            "commits/" + HEAD: self.commit,
        }[path]

    def read(self, kind, name):
        if kind == "revisions":
            return self.revs[name]
        self.assertEqual(kind, "services")
        latest = self.live[name]
        live = self.traffic if name == r.SERVICE else {latest: 100}
        return {
            "spec": {"template": {"spec": deepcopy(self.revs[latest]["spec"])}},
            "status": {
                "latestCreatedRevisionName": latest,
                "latestReadyRevisionName": latest,
                "traffic": [
                    {"revisionName": k, "percent": v, "latestRevision": k == latest} for k, v in live.items()
                ],
                "conditions": [{"type": "Ready", "status": "True" if self.ready else "False"}],
            },
        }

    def command(self, *args, extra=None, **kwargs):
        r.budget(kwargs.get("timeout", 60))
        self.commands.append(args)
        if args[0] == "git":
            if args[1:3] == ("ls-tree", BASE) and not self.previous:
                return ""
            if args[1] == "rev-parse":
                return {"HEAD": SHA, "HEAD^{tree}": "tree", "HEAD:" + r.MARKER: "hash"}[args[2]]
            return {
                "hash-object": "hash",
                "show": BASE,
                "diff": self.git_files,
                "ls-tree": "100644 blob hash",
            }[args[1]]
        if args[0] == "curl":
            return json.dumps(
                {
                    "status": "ok",
                    "db_ok": True,
                    "missing_columns_count": 0,
                    "ok": True,
                    "required_routes_ok": True,
                    "version": {"full_sha": SHA, "commit": SHA[:12]},
                }
            )
        if args[0] == "python3":
            return self.gate
        if args[0] == "bash":
            self.operations.append((args, extra))
            return "MERCHPAZ_345_" + args[3].upper() + "_DONE" if not self.incomplete else "incomplete"
        if args[:3] == ("gcloud", "logging", "read"):
            if "--limit=1" in args:
                self.assertIn(self.old, args[3])
                if self.logging_denied:
                    raise PermissionError("logging unavailable")
                self.assertIn("httpRequest.status=200", args[3])
                self.assertRegex(args[3], r'/health\?trial_preflight=[0-9a-f]{32}"')
                return json.dumps(self.preflight)
            self.assertIn(self.new, args[3])
            return json.dumps([{"insertId": str(i)} for i in range(0 if self.no_logs else 3)])
        self.assertEqual(args[:3], ("gcloud", "run", "services"))
        self.assertEqual(args[4], r.SERVICE)
        if args[3] == "update":
            self.assertIn("--no-traffic", args)
            opts = json.loads(Path(args[-1].split("=", 1)[1]).read_text())
            self.args.append(opts)
            suffix = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--revision-suffix="))
            revision = r.SERVICE + "-" + suffix
            self.assertIn(revision, (self.new, self.restored))
            self.assertNotIn(revision, self.revs)
            # Cloud Run inherits the latest template, even while traffic is pinned elsewhere.
            candidate = deepcopy(self.revs[self.live[r.SERVICE]])
            candidate["metadata"]["name"] = revision
            env = r.settings(candidate)
            for k in ("--remove-secrets", "--remove-env-vars"):
                for name in opts.get(k, []):
                    del env[name]
            for name, v in opts.get("--update-env-vars", {}).items():
                env[name] = {"name": name, "value": v}
            for name, ref in opts.get("--update-secrets", {}).items():
                key, version = ref.split(":")
                env[name] = {"name": name, "valueFrom": {"secretKeyRef": {"name": key, "key": version}}}
            candidate["spec"]["containers"][0]["env"] = list(env.values())
            if self.drift:
                candidate["metadata"]["annotations"]["network"] = "unexpected"
            self.revs[revision] = candidate
            self.live[r.SERVICE] = revision
        elif args[3] == "update-traffic":
            self.traffic = (
                {self.live[r.SERVICE]: 100}
                if args[-1] == "--to-latest"
                else {k: int(v) for k, v in (p.split("=") for p in args[-1].split(","))}
            )
            self.routes.append(self.traffic)
        else:
            self.fail("unrecognized operation")
        return ""

    def request(self, action):
        self.raw.return_value = marker(action)
        r.REVIEWED["guard"] = hashlib.sha256(marker(action)).hexdigest()

    def test_reject_non_request_or_replay(self):
        for raw in (
            marker(ACTION)[:-1],
            b"{}",
            marker("enable-all"),
            marker(ACTION).replace(b"{", b'{"base":1,'),
            marker(ACTION).replace(BASE.encode(), HEAD.encode()),
            marker(ACTION) + b" ",
            b"x" * 513,
        ):
            with self.assertRaises(r.Hold):
                r.parse(raw, BASE)
        for key, value in {
            "GITHUB_RUN_ATTEMPT": "2",
            "SOURCE_ATTEMPT": "2",
            "SOURCE_BRANCH": "feature",
            "SOURCE_EVENT": "workflow_dispatch",
            "SOURCE_SHA": HEAD,
            "GITHUB_REF_PROTECTED": "false",
            "SOURCE_REPO": "unapproved",
            "GITHUB_SHA": HEAD,
        }.items():
            with patch.dict(os.environ, {key: value}), self.assertRaises(r.Hold):
                r.process()
        self.git_files += "another\0"
        with self.assertRaises(r.Hold):
            r.process()
        self.assertFalse(self.operations or self.args)

    def test_no_reactivation_after_withdrawal(self):
        self.previous = "withdraw"
        with self.assertRaises(r.Hold):
            r.process()
        self.assertFalse(self.args or self.operations)

    def test_wrong_tree_or_parent(self):
        for override in ({"parents": [{"sha": SHA}]}, {"commit": {"tree": {"sha": "different"}}}):
            with patch.dict(self.commit, override), self.assertRaises(r.Hold):
                r.process()
        r.REVIEWED["guard"] = "0" * 64
        with self.assertRaises(r.Hold):
            r.process()
        self.assertFalse(self.operations or self.args)

    def test_cart_fix_required_before_schema_or_preview(self):
        route = "routes/agent_commerce_purchases.py"
        # Earlier #3347 let an otherwise eligible literal URL open an anonymous cart.
        self.assertNotEqual(
            self.app_guards[route], "d6372cc3da0e916399ef697e2d36a16cd061cb59e414966aa95565abad6194e2"
        )
        for action in ("migrate-345", "verify-345", "preview"):
            self.previous = "migrate-345" if action == "preview" else None
            self.request(action)
            with (
                self.subTest(action=action),
                patch.object(r, "REVIEWED", {route: self.app_guards[route]}),
                self.assertRaisesRegex(r.Hold, "reviewed code missing or changed"),
            ):
                r.process()
        self.assertFalse(self.operations or self.args or self.routes)

    def test_trial_excludes_shared_price_writes_and_shared_supply_budgets(self):
        web, gw = r.settings(self.web), r.settings(self.gw)
        for env, key in (
            (web, "STOREFRONT_READ_PRICE_WRITEBACK"),
            (gw, "SHOPIFY_GLOBAL_CATALOG_SHARED_BUDGET_ENABLED"),
            (gw, "SHOPIFY_CATALOG_SHARED_BUDGET_ENABLED"),
        ):
            for mode in ("on", "1", "shadow"):
                with (
                    self.subTest(key=key, mode=mode),
                    patch.dict(env, {key: {"value": mode}}),
                    self.assertRaisesRegex(r.Hold, "conflicting global settings"),
                ):
                    r.identity(web, gw)
            with patch.dict(env, {key: {"value": "off"}}):
                self.assertEqual(r.identity(web, gw), AGENT)

    def test_enrollment_and_clock(self):
        web, gw = r.settings(self.web), r.settings(self.gw)
        self.assertEqual(r.identity(web, gw), AGENT)
        for k in r.REGISTRY:
            with patch.dict(gw[k], value="new"), self.assertRaises(r.Hold):
                r.identity(web, gw)
        for key in (r.HOST + "STORE_READ", "SEARCH_PRIMARY_TITLE_EVIDENCE", r.HOST + "TRANSACTION"):
            with patch.dict(gw, {key: {"value": "1"}}), self.assertRaises(r.Hold):
                r.identity(web, gw)
        for moment in (r.START - 1, r.END, r.END + 1):
            self.now.return_value = moment
            with self.assertRaises(r.Hold):
                r.identity(web, gw)

    def test_enrollment_replacement_not_a_grant(self):
        r.settings(self.gw)["MCP_CATALOG_TESTERS_JSON"]["value"] = json.dumps(
            [["e" * 64, r.START, r.END, True]]
        )
        with self.assertRaises(r.Hold):
            r.process()
        self.assertFalse(self.args)

    def test_reject_non_solo_and_expired_even_if_initial_matches(self):
        for grant in (
            [["f" * 64, r.START, r.END, False]],
            [["e" * 64, r.START, r.END + 1, True]],
            [["f" * 64, r.START, r.END, True]] * 2,
        ):
            for obj in (self.gw, self.revs[r.ORIGINAL]):
                r.settings(obj)["MCP_CATALOG_TESTERS_JSON"]["value"] = json.dumps(grant)
            with self.assertRaises((r.Hold, ValueError)):
                r.process()
        self.assertFalse(self.args)

    def test_activation_is_private_and_bounded(self):
        out = io.StringIO()
        with redirect_stdout(out):
            r.process()
        self.assertNotIn(AGENT, out.getvalue() + str(self.commands))
        probes = [
            cmd[-1].split("/health", 1)[1]
            for cmd in self.commands
            if cmd[0] == "curl" and "?trial_preflight=" in cmd[-1]
        ]
        reads = [
            cmd[3] for cmd in self.commands if cmd[:3] == ("gcloud", "logging", "read") and "--limit=1" in cmd
        ]
        self.assertEqual(len(probes), 2 if r.SERVICE == "web" else 1)
        self.assertEqual(len(set(probes)), len(probes))
        self.assertEqual(len(probes), len(reads))
        for token, query in zip(probes, reads):
            self.assertIn(token, query)
        self.assertEqual(self.routes, [{self.old: 90, self.new: 10}, {self.new: 100}])
        self.assertEqual(self.args[0]["--update-secrets"][r.SCOPE], r.SCOPE + ":1")
        self.assertFalse(r.off(r.SERVICE, r.settings(self.revs[self.new])))

    def test_configuration_drift_never_moves_traffic(self):
        self.drift = True
        with self.assertRaisesRegex(r.Hold, "candidate drift"):
            r.process()
        self.assertFalse(self.routes)

    def test_no_candidate_proof_rolls_back(self):
        self.no_logs = True
        with self.assertRaisesRegex(r.Hold, "restored"):
            r.process()
        self.assertEqual(self.routes, [{self.old: 90, self.new: 10}, {self.old: 100}, {self.restored: 100}])
        self.assert_restored()

    def assert_restored(self):
        self.assertEqual(self.live[r.SERVICE], self.restored)
        self.assertEqual(self.traffic, {self.restored: 100})
        self.assertEqual(r.shape(self.revs[self.restored], {}), r.shape(self.revs[self.old], {}))
        self.assertTrue(r.off(r.SERVICE, r.settings(self.revs[self.restored])))

    def test_unserved_template_changes_are_not_inherited(self):
        def drift(kind, name):
            obj = self.read(kind, name)
            if kind == "services" and name == r.SERVICE:
                obj["spec"]["template"]["spec"]["containers"][0]["env"].append(r.ref(r.SCOPE))
            return obj

        r.describe.side_effect = drift
        with self.assertRaisesRegex(r.Hold, "template"):
            r.process()
        self.assertFalse(self.args or self.operations or self.routes)

    def test_missing_malformed_or_exhausted_clock_never_starts(self):
        for start in ("", "-1", "future", "1002"):
            with patch.dict(os.environ, {"MERCHPAZ_STARTED": start}), self.assertRaises(r.Hold):
                r.process()
        self.clock.return_value = self.cutoff
        with self.assertRaisesRegex(r.Hold, "budget"):
            r.process()
        self.assertFalse(self.args or self.routes or self.operations)

    def test_preflight_needs_a_positive_probe_record(self):
        for response in ([], [{}], [{"insertId": ""}], [{"insertId": 123}], [{"insertId": "x"}] * 2):
            self.preflight = response
            with self.assertRaises(r.Hold):
                r.process()
        self.assertFalse(self.args or self.routes or self.operations)

    def test_withdrawal_also_requires_probe_before_mutation(self):
        self.request("withdraw")
        self.revs[self.old]["spec"]["containers"][0]["env"].append(r.ref(r.SCOPE))
        self.preflight = []
        with self.assertRaisesRegex(r.Hold, "probe"):
            r.process()
        self.assertFalse(self.args or self.routes or self.operations)

    def test_clock_exhausted_after_ten_percent_spends_only_the_rollback_reserve(self):
        def expire(*args, **kwargs):
            result = self.command(*args, **kwargs)
            if self.traffic.get(self.new) == 10:
                self.clock.return_value = self.cutoff + 1
            return result

        r.run.side_effect = expire
        with self.assertRaisesRegex(r.Hold, "restored"):
            r.process()
        self.assert_restored()
        self.assertNotIn({self.new: 100}, self.routes)
        self.assertFalse(r.RESTORING.get())
        with self.assertRaisesRegex(r.Hold, "budget"):
            r.budget()

    def test_clock_exhausted_during_canary_never_promotes(self):
        def expire(*args):
            self.clock.return_value = self.cutoff + 1

        with patch.object(r, "canary", side_effect=expire), self.assertRaisesRegex(r.Hold, "restored"):
            r.process()
        self.assert_restored()
        self.assertNotIn({self.new: 100}, self.routes)

    def test_logging_denial_before_first_change(self):
        self.logging_denied = True
        with self.assertRaises(PermissionError):
            r.process()
        self.assertFalse(self.args or self.routes or self.operations)

    def test_missing_peer_access_before_first_change(self):
        del self.revs["gateway-old" if r.SERVICE == "web" else "web-old"]
        with self.assertRaises(KeyError):
            r.process()
        self.assertFalse(self.args or self.routes or self.operations)

    def test_disabled_or_mismatched_authorization_service(self):
        web = r.settings(self.web)
        for key, changed in (("MCP_OAUTH_AS_ISSUER", "https://other.example"), ("MCP_OAUTH_AS_ENABLED", "0")):
            with patch.dict(web[key], value=changed), self.assertRaises(r.Hold):
                r.process()
        self.assertFalse(self.args or self.routes or self.operations)

    def test_peer_requires_scoped_or_fully_off_settings(self):
        web, gateway = r.settings(self.web), r.settings(self.gw)
        for env, delta in (
            (web, {r.MODE: {"value": "1"}}),
            (web, {r.MODE: {"value": "preview"}, r.SCOPE: r.ref(r.SCOPE)}),
            (gateway, {r.RANK[0]: {"value": "1"}}),
            (gateway, {r.SCOPE: r.ref(r.SCOPE)}),
        ):
            with patch.dict(env, delta), self.assertRaises(r.Hold):
                r.identity(web, gateway)
        web.update({r.MODE: {"value": "preview"}, r.SCOPE: r.ref(r.SCOPE), r.GRANT: r.ref(r.GRANT)})
        gateway.update(
            {
                r.ACCURACY: {"value": AGENT},
                r.SCOPE: r.ref(r.SCOPE),
                r.RANK[0]: {"value": "1"},
                r.RANK[1]: {"value": "1"},
            }
        )
        self.assertEqual(r.identity(web, gateway), AGENT)
        for env in (web, gateway):
            with (
                patch.dict(env[r.SCOPE]["valueFrom"]["secretKeyRef"], key="latest"),
                self.assertRaises(r.Hold),
            ):
                r.identity(web, gateway)
        with patch.dict(gateway[r.ACCURACY], value="another"), self.assertRaises(r.Hold):
            r.identity(web, gateway)

    def test_post_check_logging_denial_restores_prior_template(self):
        def deny_logs(*args, **kwargs):
            if args[:3] == ("gcloud", "logging", "read") and "--limit=3" in args:
                raise PermissionError("logging unavailable")
            return self.command(*args, **kwargs)

        r.run.side_effect = deny_logs
        with self.assertRaisesRegex(r.Hold, "restored"):
            r.process()
        self.assert_restored()

    def test_restore_exact_disabled_values_not_just_absence(self):
        self.no_logs = True
        key = r.MODE if r.SERVICE == "web" else r.RANK[0]
        self.revs[self.old]["spec"]["containers"][0]["env"].append({"name": key, "value": "0"})
        with self.assertRaisesRegex(r.Hold, "restored"):
            r.process()
        self.assert_restored()
        self.assertEqual(self.args[-1]["--update-env-vars"], {key: "0"})
        self.assertEqual(len(self.args), 2)

    def test_restore_on_timeout_after_candidate_accepted(self):
        def command(*args, **kwargs):
            result = self.command(*args, **kwargs)
            if args[:4] == ("gcloud", "run", "services", "update") and len(self.args) == 1:
                raise TimeoutError("uncertain outcome")
            return result

        r.run.side_effect = command
        with self.assertRaisesRegex(r.Hold, "restored"):
            r.process()
        self.assert_restored()
        self.assertEqual(self.routes, [{self.restored: 100}])

    def test_no_rollback_to_unrelated_candidate(self):
        def drift(*args):
            self.revs["foreign"] = rev("foreign", {})
            self.live[r.SERVICE] = "foreign"
            raise RuntimeError("concurrent update")

        with patch.object(r, "canary", side_effect=drift), self.assertRaisesRegex(r.Hold, "unverified"):
            r.process()
        self.assertEqual(self.live[r.SERVICE], "foreign")
        self.assertEqual(len(self.args), 1)
        self.assertEqual(len(self.routes), 1)

    def test_late_failure_restores_disabled_configuration(self):
        def health(*args):
            if self.traffic == {self.new: 100}:
                raise TimeoutError("lost a post-promotion response")

        with patch.object(r, "health", side_effect=health), self.assertRaisesRegex(r.Hold, "restored"):
            r.process()
        self.assert_restored()
        self.assertEqual(self.routes[-2:], [{self.old: 100}, {self.restored: 100}])

    def test_rollback_must_prove_exact_parity_before_promoting(self):
        def failure(*args, **kwargs):
            result = self.command(*args, **kwargs)
            if self.restored in self.revs:
                self.revs[self.restored]["metadata"]["annotations"]["network"] = "drift"
            return result

        self.no_logs = True
        r.run.side_effect = failure
        with self.assertRaisesRegex(r.Hold, "rollback unverified"):
            r.process()
        self.assertEqual(self.traffic, {self.old: 100})
        self.assertEqual(len(self.args), 2)

    def test_partial_withdrawal_and_failed_health_never_restore_trial(self):
        self.request("withdraw")
        self.revs[self.old]["spec"]["containers"][0]["env"].append(r.ref(r.SCOPE))

        def fail_after_removal(*args):
            if self.traffic == {self.new: 100}:
                raise TimeoutError()

        with (
            patch.object(r, "health", side_effect=fail_after_removal),
            self.assertRaisesRegex(r.Hold, "withdrawal"),
        ):
            r.process()
        self.assertEqual(self.args, [{"--remove-secrets": [r.SCOPE]}])
        self.assertEqual(self.traffic, {self.new: 100})
        self.assertTrue(r.off(r.SERVICE, r.settings(self.revs[self.new])))

    def test_withdrawal_never_removes_other_versions(self):
        self.request("withdraw")
        other = r.ref(r.SCOPE)
        other["valueFrom"]["secretKeyRef"]["key"] = "2"
        self.revs[self.old]["spec"]["containers"][0]["env"].append(other)
        with self.assertRaises(r.Hold):
            r.process()
        self.assertFalse(self.args or self.routes)

    def test_withdraw_even_when_expired_or_revoked(self):
        self.request("withdraw")
        self.now.return_value = r.END + 1
        del self.revs[r.ORIGINAL]
        r.REVIEWED.clear()
        for name in ("gateway-old", "web-old"):
            self.revs[name]["spec"]["containers"][0]["env"].append(
                {"name": r.SCOPE, "valueFrom": {"secretKeyRef": {"name": r.SCOPE, "key": "1"}}}
            )
        self.web["spec"]["containers"][0]["env"].append({"name": r.MODE, "value": "preview"})
        out = io.StringIO()
        with redirect_stdout(out):
            r.process()
        self.assertIn("TRIAL_PEER_STILL_ACTIVE", out.getvalue())
        self.assertNotIn("TRIAL_BOTH_OFF", out.getvalue())
        self.assertEqual(self.args, [{"--remove-env-vars": [r.MODE], "--remove-secrets": [r.SCOPE]}])
        self.assertFalse(self.operations)
        self.assertEqual(self.routes, [{self.new: 100}])

    def test_both_off_only_after_cross_check(self):
        self.request("withdraw")
        out = io.StringIO()
        with redirect_stdout(out):
            r.process()
        self.assertIn("TRIAL_BOTH_OFF", out.getvalue())
        self.assertFalse(self.operations or self.routes or self.args)

    def test_ambiguous_status_and_sink_redaction(self):
        self.ready = False
        with self.assertRaises(r.Hold):
            r.process()
        out = io.StringIO()
        with (
            patch.object(r.sys, "argv", ["workflow"]),
            patch.object(r, "process", side_effect=Exception(AGENT)),
            redirect_stdout(out),
        ):
            self.assertEqual(r.main(), 1)
        self.assertNotIn(AGENT, out.getvalue())
        self.assertFalse(self.operations or self.args)

    def test_capacity_gate_and_job_time_reserved_before_launch(self):
        self.clock.return_value = self.cutoff - 610
        with self.assertRaisesRegex(r.Hold, "budget"):
            r.process()
        self.assertFalse(self.operations or self.args)
        self.assertFalse(any(cmd[0] == "python3" for cmd in self.commands))

    def test_migration_has_no_activation_and_verify_cannot_migrate(self):
        self.previous = None
        for action, mode in (("migrate-345", "migrate"), ("verify-345", "verify")):
            self.request(action)
            r.process()
            args, env = self.operations[-1]
            self.assertEqual(args[2:], ("scripts/ops/merchpaz_db.py", mode, SHA))
            self.assertEqual(env["IMAGE"], DB_IMAGE)
            self.assertEqual(env["SECRETS"], "DATABASE_URL=DATABASE_URL:latest")
        self.assertEqual(len(self.operations), 2)
        self.assertFalse(self.args or self.routes)

    def test_web_never_enables_creation(self):
        r.process()
        self.assertEqual(
            self.args,
            [
                {
                    "--update-env-vars": {r.MODE: "preview"},
                    "--update-secrets": {r.SCOPE: r.SCOPE + ":1", r.GRANT: r.GRANT + ":1"},
                }
            ],
        )
        self.assertEqual([a[3] for a, env in self.operations], ["verify"])

    def test_missing_database_gate_or_role(self):
        for result in ("", "GATE_CLOSED", "GATE_OPEN\nGATE_OPEN", "GATE_OPEN\nother"):
            self.gate = result
            with self.assertRaises(r.Hold):
                r.process()
        self.gate = "GATE_OPEN"
        self.revs["worker-old"]["status"]["imageDigest"] = "bad"
        with self.assertRaises(r.Hold):
            r.process()
        self.assertFalse(self.operations or self.args)

    def test_ambiguous_database_result_never_retries(self):
        self.incomplete = True
        with self.assertRaisesRegex(r.Hold, "completion proof"):
            r.process()
        self.assertEqual(len(self.operations), 1)
        self.assertFalse(self.args)


if __name__ == "__main__":
    unittest.main()
