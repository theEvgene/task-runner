"""Real Git and signed disposable queue; only desktop/scheduler/process I/O doubled."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
import rollout_handoff as handoff
from rollout_evidence import bridge, digest
from operator_config import Refused, revision, current_marker_path
from worker_rollout_fixtures import fake_links, checkout, git


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rollout-handoff-222-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout = checkout(self.root / "checkout", "https://example.invalid/team/task-runner.git")
        git(self.checkout, "add", ".")
        git(self.checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
        self.target = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "update-ref", "refs/remotes/origin/main", self.target)
        self.desktop = self.root / "Desktop"
        self.desktop.mkdir()
        share = self.root / "share"
        share.mkdir()
        self.raw = {"schema": "lenovo-worker-queues/1", "sharedDir": str(share),
                    "trashDir": str(self.root / "trash"), "smb": {"fixtureLocalDir": str(share)}, "queues": {}}
        self.keys = {}
        for name in ("primary", "secondary"):
            queue = share / name
            for child in ("jobs", "results", "claims", "starts", "releases"):
                (queue / child).mkdir(parents=True)
            keyfile = self.root / (name + ".key")
            key = (b"p" if name == "primary" else b"s") * 32
            keyfile.write_bytes(key)
            self.keys[name] = key
            self.raw["queues"][name] = {"queueDir": str(queue), "keyFile": str(keyfile),
                                        "stateDir": str(self.root / (name + "-state"))}
        self.config = self.root / "lenovo-worker.json"
        self.config.write_text(json.dumps(self.raw), encoding="utf-8")
        self.token, self.job_id = "a" * 32, "b" * 32
        self.now = 1000.0
        self.scheduled, self.actions = [], []
        self.marker = current_marker_path(self.checkout)
        self.ticket_dir = self.root / "rollout-restarts" / self.token
        self.publish_job()

    def publish(self, kind, payload, name="secondary", job_id=None):
        job_id = job_id or self.job_id
        folder = {"job": "jobs", "claim": "claims", "start": "starts", "result": "results", "release": "releases"}[kind]
        raw = bridge.seal({**payload, "kind": kind, "id": job_id}, self.keys[name])
        bridge.publish(str(Path(self.raw["queues"][name]["queueDir"]) / folder), job_id, raw)
        return raw

    def publish_job(self, mode="single", name="secondary", job_id=None):
        script = "apply-dual-host.mjs" if mode == "dual" else "apply-host.mjs"
        args = ["node", str(self.checkout / "scripts/two_host_rollout" / script), "--checkout", str(self.checkout),
                "--target-sha", self.target, "--is-latest", "true", "--host-label", "lenovo", "--worker-handoff", self.token]
        command = 'powershell.exe -NoProfile -NonInteractive -Command "& ' + " ".join("'" + a.replace("'", "''") + "'" for a in args) + '"'
        raw = self.publish("job", {"command": command, "working_directory": str(self.checkout),
                                   "expected_working_directory": str(self.checkout)}, name, job_id)
        claim = {"schema": "lenovo-job-claim/1", "owner": {"instance": "fixture", "pid": 1234},
                 "generation": "c" * 32, "resources": [], "job_envelope_sha256": digest(raw),
                 "state": "owned-unknown-until-signed-result"}
        self.publish("claim", claim, name, job_id)
        self.publish("start", {**claim, "schema": "lenovo-job-start/1", "child_pid": 5678}, name, job_id)
        return claim

    def schedule(self, mode="single"):
        def scheduler(ticket):
            self.scheduled.append(ticket)
            return {"state": "scheduled", "taskName": "task-runner-worker-restart-" + self.token,
                    "notBefore": ticket["notBefore"], "expiresAt": ticket["expiresAt"]}
        return handoff.schedule(self.checkout, self.config, self.target, self.token, mode,
            sync=lambda path: handoff.desktop_worker.synchronize(path, desktop=self.desktop, io=fake_links),
            scheduler=scheduler, clock=lambda: self.now)

    def green(self, handoff_receipt, *, release=True, exit_code=0, wrong_token=False):
        ticket = self.scheduled[-1]
        host = {"schema": "two-host-rollout-host/1", "verdict": "updated", "host": "lenovo", "isLatest": True,
                "checkout": str(self.checkout), "targetSha": self.target, "head": self.target,
                "originMain": self.target, "branch": "main", "clean": True, "skills": {"state": "current"}}
        evidence = {**handoff_receipt, "token": "d" * 32} if wrong_token else handoff_receipt
        if ticket["mode"] == "dual":
            outer = {"schema": "two-host-dual-host/1", "verdict": "updated", "host": "lenovo", "isLatest": True,
                     "taskRunner": host, "pat": {"ok": True}, "workerHandoff": evidence}
        else:
            outer = {**host, "workerHandoff": evidence}
        raw = self.publish("result", {"status": "completed", "exit_code": exit_code, "timed_out": False,
                                       "output_truncated": False, "stdout": json.dumps(outer)})
        if release:
            queue = Path(self.raw["queues"]["secondary"]["queueDir"])
            claim = bridge.open_envelope((queue / "claims" / (self.job_id + ".json")).read_bytes(), self.keys["secondary"], "claim", self.job_id)
            self.publish("release", {**claim, "schema": "lenovo-job-release/1", "result_envelope_sha256": digest(raw)})

    def run_ticket(self, *, detached=lambda configs: None, act=None):
        def sleep(seconds):
            self.now += seconds
        def default_act(intent, path, checkout):
            self.actions.append(intent)
            self.assertGreaterEqual(self.now, self.scheduled[-1]["notBefore"])
            return {"outcome": "stopped" if intent == "stop" else "ready"}, 0
        return handoff.run_restart(self.checkout, self.config, self.token, detached=detached,
            act=act or default_act, clock=lambda: self.now, sleep=sleep, monotonic=lambda: self.now)

    def test_verified_marker_shortcuts_then_green_release_restart_once(self):
        receipt = self.schedule()
        self.assertEqual(receipt["state"], "scheduled", receipt)
        self.assertEqual(receipt["jobId"], self.job_id)
        self.assertEqual(self.scheduled[0]["job"]["queue"], "secondary")
        self.assertEqual(revision(self.checkout)["rolloutMarker"], "verified")
        self.assertEqual(receipt["marker"]["head"], self.target)
        self.assertEqual(set(receipt["shortcuts"]["created"]), set(handoff.desktop_worker.ENTRIES))
        self.assertEqual(self.scheduled[0]["notBefore"], 1005)
        self.assertEqual(self.scheduled[0]["expiresAt"], 1025)
        self.assertEqual(self.actions, [])
        self.green(receipt)
        result = self.run_ticket()
        self.assertEqual(result["state"], "restarted", result)
        self.assertEqual(self.actions, ["stop", "start"])
        persisted = (self.ticket_dir / "restart-receipt.json").read_bytes()
        self.assertEqual(self.run_ticket()["state"], "refused")
        self.assertEqual(self.actions, ["stop", "start"])
        self.assertEqual((self.ticket_dir / "restart-receipt.json").read_bytes(), persisted)

    def test_dual_rollout_restarts_only_after_both_verified(self):
        queue = Path(self.raw["queues"]["secondary"]["queueDir"])
        for folder in ("jobs", "claims", "starts"):
            (queue / folder / (self.job_id + ".json")).unlink()
        self.publish_job(mode="dual")
        receipt = self.schedule(mode="dual")
        self.assertEqual(receipt["state"], "scheduled", receipt)
        self.green(receipt)
        self.assertEqual(self.run_ticket()["state"], "restarted")
        self.assertEqual(self.actions, ["stop", "start"])

    def test_missing_result_never_stops(self):
        self.assertEqual(self.schedule()["state"], "scheduled")
        self.assertEqual(self.run_ticket()["reason"], "rollout-result-not-settled")
        self.assertEqual(self.actions, [])

    def test_tampered_result_never_stops(self):
        receipt = self.schedule()
        self.green(receipt)
        path = Path(self.raw["queues"]["secondary"]["queueDir"]) / "results" / (self.job_id + ".json")
        value = json.loads(path.read_text(encoding="utf-8"))
        value["mac"] = "0" * 64
        path.write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual(self.run_ticket()["state"], "refused")
        self.assertEqual(self.actions, [])

    def test_revision_marker_does_not_overwrite_foreign_file(self):
        self.marker.write_text('{"foreign":true}', encoding="utf-8")
        receipt = self.schedule()
        self.assertEqual(receipt["reason"], "revision-marker-conflict")
        self.assertEqual(json.loads(self.marker.read_text()), {"foreign": True})
        self.assertEqual(self.scheduled, [])

    def test_no_result_or_release_never_stops(self):
        receipt = self.schedule()
        self.assertEqual(receipt["state"], "scheduled", receipt)
        self.green(receipt, release=False)
        result = self.run_ticket()
        self.assertEqual((result["state"], result["reason"]), ("refused", "rollout-result-not-settled"))
        self.assertEqual(self.actions, [])

    def test_nonzero_result_refuses(self):
        receipt = self.schedule()
        self.green(receipt, exit_code=7)
        result = self.run_ticket()
        self.assertEqual(result["reason"], "rollout-result-not-green")
        self.assertEqual(self.actions, [])

    def test_wrong_nonce_refuses(self):
        receipt = self.schedule()
        self.green(receipt, wrong_token=True)
        self.assertEqual(self.run_ticket()["reason"], "rollout-result-not-green")
        self.assertEqual(self.actions, [])

    def test_ambiguous_jobs_refuse_before_marker_or_shortcuts(self):
        self.publish_job(name="primary", job_id="e" * 32)
        receipt = self.schedule()
        self.assertEqual(receipt["reason"], "rollout-job-missing-or-ambiguous")
        self.assertFalse(self.marker.exists())
        self.assertEqual(list(self.desktop.iterdir()), [])
        self.assertEqual(self.scheduled, [])

    def test_foreign_shortcut_refusal_never_schedules(self):
        folder = self.desktop / "Worker"
        folder.mkdir()
        (folder / "foreign.txt").write_text("keep", encoding="utf-8")
        receipt = self.schedule()
        self.assertEqual((receipt["state"], receipt["reason"]), ("partial", "shortcuts-not-verified"))
        self.assertEqual(self.scheduled, [])
        self.assertEqual((folder / "foreign.txt").read_text(), "keep")

    def test_restart_requires_independent_process_and_current_revision(self):
        receipt = self.schedule()
        self.green(receipt)
        def refuse(configs):
            raise Refused("restart-not-independent")
        result = self.run_ticket(detached=refuse)
        self.assertEqual(result["reason"], "restart-not-independent")
        self.assertEqual(self.actions, [])

    def test_independence_is_checked_against_the_configured_role_records(self):
        receipt = self.schedule()
        self.green(receipt)
        observed = []
        result = self.run_ticket(detached=observed.append)
        self.assertEqual(result["state"], "restarted", result)
        self.assertEqual(set(observed[0]), {"primary", "secondary"})
        for name in ("primary", "secondary"):
            self.assertEqual(observed[0][name]["stateDir"],
                             str(self.root / (name + "-state")))

    def test_stale_revision_refuses_start_and_scheduled_restart(self):
        receipt = self.schedule()
        self.green(receipt)
        git(self.checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "later")
        with self.assertRaisesRegex(Refused, "rollout-stale"):
            revision(self.checkout)
        result = self.run_ticket()
        self.assertEqual(result["reason"], "rollout-revision-unverified")
        self.assertEqual(self.actions, [])

    def test_budget_overrun_is_not_success_but_start_is_not_abandoned(self):
        receipt = self.schedule()
        self.green(receipt)
        def act(intent, *args):
            self.actions.append(intent)
            if intent == "stop":
                self.now = 1026
            return {"outcome": "stopped" if intent == "stop" else "ready"}, 0
        result = self.run_ticket(act=act)
        self.assertEqual((result["state"], result["reason"]), ("late", "restart-budget-exceeded"))
        self.assertEqual(self.actions, ["stop", "start"])


@unittest.skipUnless(os.name == "nt", "native Windows principal translation required")
class ReadbackSidTests(unittest.TestCase):
    """Windows Task Scheduler readback may be a SID or an account name (DOMAIN\\user)."""
    def test_sid_and_account_name_resolve_identically_and_fail_closed(self):
        script = ROOT / "scripts" / "lenovo_worker" / "rollout-task.ps1"
        probe = r'''
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:ROLLOUT_TASK_PS, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'rollout-task.ps1 does not parse' }
$fn = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -eq 'Resolve-ReadbackSid' }, $true)
if (!$fn) { throw 'rollout-task.ps1 has no Resolve-ReadbackSid' }
Invoke-Expression $fn.Extent.Text
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$out = [ordered]@{ sid = Resolve-ReadbackSid $sid; account = Resolve-ReadbackSid $account; accountName = $account }
foreach ($bad in @('', 'no-such-account-222\user')) {
    try { $null = Resolve-ReadbackSid $bad; $out[$bad] = 'accepted' } catch { $out[$bad] = 'refused' }
}
$out | ConvertTo-Json -Compress
'''
        run = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", probe],
                             capture_output=True, text=True, encoding="utf-8", timeout=120,
                             env={**os.environ, "ROLLOUT_TASK_PS": str(script)})
        self.assertEqual(run.returncode, 0, run.stderr)
        observed = json.loads(run.stdout)
        expected = observed["sid"]
        self.assertRegex(expected, r"^S-[0-9-]+$")
        self.assertIn("\\", observed["accountName"])
        self.assertNotEqual(observed["accountName"], expected)
        self.assertEqual(observed["account"], expected)
        self.assertEqual(observed[""], "refused")
        self.assertEqual(observed["no-such-account-222\\user"], "refused")


if __name__ == "__main__":
    unittest.main()
