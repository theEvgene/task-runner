"""Contract tests for resolvable-only discussion counts, listings, and actions."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TEST_DIR = Path(__file__).resolve().parent
for entry in (str(SCRIPTS_DIR), str(TEST_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from gitlab_fakes import FakeGitLab, KEY1, SHA1, URL1, add_success_pipeline, run_cli  # noqa: E402
import test_slice_discussions_reply  # noqa: E402
from test_slice_discussions_reply import FakeGitLabAPI, _run_cli  # noqa: E402
from t_gitlab.bridge_stage import build_lenovo_argv  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.state import compute_op_request_digest, operation_matches_request  # noqa: E402

SYSTEM_DISC = {
    "id": "disc-sys",
    "individual_note": True,
    "notes": [
        {
            "id": 501,
            "author": {"username": "gitlab", "bot": False},
            "system": True,
            "resolvable": False,
            "resolved": None,
            "body": "assigned to @alice",
        }
    ],
}
BOT_NONRES_DISC = {
    "id": "disc-nonres-bot",
    "individual_note": True,
    "notes": [
        {
            "id": 502,
            "author": {"username": "ci-bot", "bot": True},
            "system": False,
            "resolvable": False,
            "resolved": None,
            "body": "Automated coverage report",
        }
    ],
}
OPEN_DISC = {
    "id": "disc-open",
    "individual_note": False,
    "notes": [
        {
            "id": 503,
            "author": {"username": "reviewer", "bot": False},
            "system": False,
            "resolvable": True,
            "resolved": False,
            "body": "Please fix this.",
        }
    ],
}
RESOLVED_DISC = {
    "id": "disc-resolved",
    "individual_note": False,
    "notes": [
        {
            "id": 504,
            "author": {"username": "alice", "bot": False},
            "system": False,
            "resolvable": True,
            "resolved": True,
            "body": "Fixed.",
        }
    ],
}


class ResolvableFilteringTests(unittest.TestCase):
    def test_overview_ignores_non_resolvable_and_system_notes(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.discussions[KEY1] = [SYSTEM_DISC, BOT_NONRES_DISC]
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code, out = run_cli(["overview", "--url", URL1, *common], fake)
            self.assertEqual(code, 0)
            self.assertEqual(
                out["discussions"],
                {
                    "status": "known",
                    "complete": True,
                    "has_unresolved": False,
                    "unresolved_count": 0,
                    "resolvable_count": 0,
                    "total_discussions": 0,
                    "non_resolvable_count": 2,
                },
            )
            self.assertNotIn("discussions", [a["kind"] for a in out["next_actions"]])

            fake.discussions[KEY1] = [OPEN_DISC]
            code_open, out_open = run_cli(["overview", "--url", URL1, *common], fake)
            self.assertEqual(code_open, 0)
            self.assertTrue(out_open["discussions"]["has_unresolved"])
            self.assertEqual(out_open["discussions"]["total_discussions"], 1)
            self.assertEqual(out_open["discussions"]["resolvable_count"], 1)
            self.assertEqual(out_open["discussions"]["non_resolvable_count"], 0)
            self.assertIn("discussions", [a["kind"] for a in out_open["next_actions"]])

    def test_discussions_default_hides_non_resolvable_and_system_notes(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        fake.discussions[KEY1] = [SYSTEM_DISC, BOT_NONRES_DISC]
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code, out = run_cli(["discussions", "--url", URL1, *common], fake)
            self.assertEqual(code, 0)
            self.assertEqual(out["summary"]["total_discussions"], 0)
            self.assertEqual(out["discussions"], [])
            kinds = {a["kind"] for a in out["next_actions"]}
            self.assertNotIn("reply", kinds)
            self.assertNotIn("resolve", kinds)

            string_false_disc = {
                "id": "disc-str-false",
                "individual_note": True,
                "notes": [
                    {
                        "id": 505,
                        "author": {"username": "ci-bot", "bot": True},
                        "system": False,
                        "resolvable": "false",
                        "resolved": False,
                        "body": "String false resolvable",
                    }
                ],
            }
            fake.discussions[KEY1] = [string_false_disc]
            code_sf, out_sf = run_cli(["discussions", "--url", URL1, *common], fake)
            self.assertEqual(code_sf, 0)
            self.assertEqual(out_sf["summary"]["total_discussions"], 0)
            self.assertEqual(out_sf["discussions"], [])
            kinds_sf = {a["kind"] for a in out_sf["next_actions"]}
            self.assertNotIn("reply", kinds_sf)
            self.assertNotIn("resolve", kinds_sf)

            code_sf_opt, out_sf_opt = run_cli(
                ["discussions", "--url", URL1, "--include-non-resolvable", *common],
                fake,
            )
            self.assertEqual(code_sf_opt, 0)
            self.assertEqual(out_sf_opt["summary"]["total_discussions"], 1)
            self.assertFalse(out_sf_opt["discussions"][0]["notes"][0]["resolvable"])

            fake.discussions[KEY1] = [SYSTEM_DISC, BOT_NONRES_DISC, OPEN_DISC, RESOLVED_DISC]
            code_mixed, out_mixed = run_cli(["discussions", "--url", URL1, *common], fake)
            self.assertEqual(code_mixed, 0)
            self.assertEqual(out_mixed["summary"]["total_discussions"], 2)
            self.assertEqual(out_mixed["summary"]["unresolved_discussions"], 1)
            self.assertEqual({d["id"] for d in out_mixed["discussions"]}, {"disc-open", "disc-resolved"})
            actions = out_mixed["next_actions"]
            reply = next(a for a in actions if a["kind"] == "reply")
            self.assertEqual(reply["args"]["discussion_id"], "disc-open")
            self.assertIn("disc-open", {a["args"].get("discussion_id") for a in actions if a["kind"] == "resolve"})

    def test_discussions_opt_in_non_resolvable_never_suggests_reply_or_resolve(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        fake.discussions[KEY1] = [SYSTEM_DISC, BOT_NONRES_DISC]
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code, out = run_cli(["discussions", "--url", URL1, "--include-non-resolvable", *common], fake)
            self.assertEqual(code, 0)
            self.assertTrue(out["summary"]["include_non_resolvable"])
            self.assertEqual(out["summary"]["total_discussions"], 1)
            self.assertEqual([d["id"] for d in out["discussions"]], ["disc-nonres-bot"])
            self.assertFalse(out["discussions"][0]["notes"][0]["resolvable"])
            kinds = {a["kind"] for a in out["next_actions"]}
            self.assertNotIn("reply", kinds)
            self.assertNotIn("resolve", kinds)

            mixed_sys_nonres = {
                "id": "disc-mixed-sys-nonres",
                "individual_note": False,
                "notes": [SYSTEM_DISC["notes"][0], BOT_NONRES_DISC["notes"][0]],
            }
            fake.discussions[KEY1] = [SYSTEM_DISC, BOT_NONRES_DISC, mixed_sys_nonres]
            code_sys, out_sys = run_cli(
                ["discussions", "--url", URL1, "--include-system", *common],
                fake,
            )
            self.assertEqual(code_sys, 0)
            self.assertEqual(out_sys["summary"]["total_discussions"], 1)
            self.assertEqual([d["id"] for d in out_sys["discussions"]], ["disc-sys"])
            kinds_sys = {a["kind"] for a in out_sys["next_actions"]}
            self.assertNotIn("reply", kinds_sys)
            self.assertNotIn("resolve", kinds_sys)
            fake.discussions[KEY1] = [SYSTEM_DISC, BOT_NONRES_DISC]

            code_all, out_all = run_cli(
                ["discussions", "--url", URL1, "--include-non-resolvable", "--include-system", *common],
                fake,
            )
            self.assertEqual(code_all, 0)
            self.assertEqual(out_all["summary"]["total_discussions"], 2)
            kinds_all = {a["kind"] for a in out_all["next_actions"]}
            self.assertNotIn("reply", kinds_all)
            self.assertNotIn("resolve", kinds_all)

    def test_targeted_non_resolvable_discussion_and_note(self) -> None:
        mixed_target_disc = {
            "id": "disc-mixed-target",
            "individual_note": False,
            "notes": [
                {**BOT_NONRES_DISC["notes"][0], "id": 506},
                {**SYSTEM_DISC["notes"][0], "id": 507},
            ],
        }

        class TargetAPI(FakeGitLabAPI):
            def __init__(self) -> None:
                super().__init__()
                self.discussions.extend([BOT_NONRES_DISC, SYSTEM_DISC, mixed_target_disc])

            def __call__(self, argv, *, input=None, env=None, **kwargs):
                method = argv[argv.index("--method") + 1]
                path = argv[-1]
                if method == "GET" and path.endswith("/discussions/disc-nonres-bot"):
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(BOT_NONRES_DISC), stderr="")
                if method == "GET" and path.endswith("/discussions/disc-sys"):
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(SYSTEM_DISC), stderr="")
                if method == "GET" and path.endswith("/discussions/disc-mixed-target"):
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(mixed_target_disc), stderr="")
                return super().__call__(argv, input=input, env=env, **kwargs)

        url = test_slice_discussions_reply.Slice1DiscussionsReplyTests.MR_URL
        client = GitLabClient(runner=TargetAPI())
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code_d, out_d = _run_cli(
                ["discussions", "--url", url, "--discussion-id", "disc-nonres-bot", *common],
                client,
            )
            self.assertEqual(code_d, 0)
            self.assertEqual(out_d["summary"]["total_discussions"], 1)
            self.assertEqual(out_d["discussions"][0]["id"], "disc-nonres-bot")
            self.assertEqual(out_d["discussions"][0]["latest_note"]["id"], 502)
            kinds_d = {a["kind"] for a in out_d["next_actions"]}
            self.assertNotIn("reply", kinds_d)
            self.assertNotIn("resolve", kinds_d)

            code_n, out_n = _run_cli(
                ["discussions", "--url", url, "--note-id", "502", *common],
                client,
            )
            self.assertEqual(code_n, 0)
            self.assertEqual(out_n["discussions"][0]["id"], "disc-nonres-bot")
            self.assertEqual(out_n["discussions"][0]["latest_note"]["id"], 502)
            kinds_n = {a["kind"] for a in out_n["next_actions"]}
            self.assertNotIn("reply", kinds_n)
            self.assertNotIn("resolve", kinds_n)

            code_sd, out_sd = _run_cli(
                ["discussions", "--url", url, "--discussion-id", "disc-sys", *common],
                client,
            )
            self.assertEqual(code_sd, 0)
            self.assertEqual(out_sd["summary"]["total_discussions"], 1)
            self.assertEqual(out_sd["discussions"][0]["id"], "disc-sys")
            self.assertEqual(out_sd["discussions"][0]["latest_note"]["id"], 501)
            kinds_sd = {a["kind"] for a in out_sd["next_actions"]}
            self.assertNotIn("reply", kinds_sd)
            self.assertNotIn("resolve", kinds_sd)

            code_sn, out_sn = _run_cli(
                ["discussions", "--url", url, "--note-id", "501", *common],
                client,
            )
            self.assertEqual(code_sn, 0)
            self.assertEqual(out_sn["summary"]["total_discussions"], 1)
            self.assertEqual(out_sn["discussions"][0]["id"], "disc-sys")
            self.assertEqual(out_sn["discussions"][0]["latest_note"]["id"], 501)
            kinds_sn = {a["kind"] for a in out_sn["next_actions"]}
            self.assertNotIn("reply", kinds_sn)
            self.assertNotIn("resolve", kinds_sn)

            code_mt, out_mt = _run_cli(
                ["discussions", "--url", url, "--discussion-id", "disc-mixed-target", *common],
                client,
            )
            self.assertEqual(code_mt, 0)
            self.assertEqual(out_mt["summary"]["total_discussions"], 1)
            self.assertEqual([n["id"] for n in out_mt["discussions"][0]["notes"]], [506])
            self.assertEqual(out_mt["discussions"][0]["latest_note"]["id"], 506)

    def test_validate_and_bridge_wire_include_non_resolvable_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code, plan = run_cli(
                ["validate", "--target-command", "discussions", "--url", URL1, "--include-non-resolvable", *common]
            )
            self.assertEqual(code, 0)
            self.assertTrue(plan["validated_params"]["include_non_resolvable"])
            self.assertIn("--include-non-resolvable", plan["next_actions"][0]["command"])
            argv, *_ = build_lenovo_argv(
                "discussions",
                plan["validated_params"],
                {"lenovo_checkout": "X:/repo", "lenovo_python": "python"},
                "op-flag",
            )
            self.assertIn("--include-non-resolvable", argv)

        old = {"url": URL1, "unresolved": False, "include_system": False}
        record = {
            "command": "discussions",
            "params": old,
            "request_digest": compute_op_request_digest("discussions", old),
        }
        self.assertTrue(
            operation_matches_request(
                record,
                "discussions",
                {"url": URL1, "unresolved": False, "include_system": False, "include_non_resolvable": False},
            )
        )
        self.assertFalse(
            operation_matches_request(
                record,
                "discussions",
                {"url": URL1, "unresolved": False, "include_system": False, "include_non_resolvable": True},
            )
        )


if __name__ == "__main__":
    unittest.main()
