"""Invalid auto-merge --plan input must fail clean: no persistent state created.

Regression for the validation matrix run where every invalid auto-merge case
left a persistent state directory behind (state_exists=true), even though only
the intended JSONL call log should be written.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

if __package__:
    from .bridge_target_fixtures import parser_double  # noqa: F401
else:
    from bridge_target_fixtures import parser_double  # noqa: F401
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitlabError  # noqa: E402

MR_URL = "https://gitlab.example/group/proj/-/merge_requests/7"

# (label, argv-after-"auto-merge", expected error code) covering every failure
# class from the offline validation matrix.
INVALID_CASES = [
    ("missing_action", [], "invalid_auto_merge_action"),
    ("unknown_action", ["bogus"], "invalid_auto_merge_action"),
    ("enable_missing_host", ["enable", "--project", "group/proj"], "missing_host"),
    ("enable_blank_host", ["enable", "--host", "   ", "--project", "group/proj"], "missing_host"),
    ("enable_missing_project", ["enable", "--host", "gitlab.example"], "missing_project"),
    ("enable_blank_project", ["enable", "--host", "gitlab.example", "--project", "  "], "missing_project"),
    ("enable_invalid_host", ["enable", "--host", "bad host", "--project", "group/proj"], "invalid_host"),
    ("enable_invalid_project_no_group", ["enable", "--host", "gitlab.example", "--project", "bad"], "invalid_project"),
    ("enable_invalid_project_dotdot", ["enable", "--host", "gitlab.example", "--project", "a/../b"], "invalid_project"),
    ("enable_invalid_branch_space", ["enable", "--host", "gitlab.example", "--project", "group/proj",
                                     "--target-branch", "bad branch"], "invalid_branch"),
    ("enable_invalid_branch_dotdot", ["enable", "--host", "gitlab.example", "--project", "group/proj",
                                      "--target-branch", "a..b"], "invalid_branch"),
    ("history_limit_zero", ["history", "--limit", "0"], "invalid_limit"),
    ("history_limit_501", ["history", "--limit", "501"], "invalid_limit"),
    ("history_limit_negative", ["history", "--limit", "-1"], "invalid_limit"),
    ("exclude_missing_url", ["exclude"], "missing_url"),
    ("include_missing_url", ["include"], "missing_url"),
    ("exclude_blank_url", ["exclude", "--url", "   "], "missing_url"),
    ("exclude_http_url", ["exclude", "--url", "http://bad/x"], "invalid_mr_url"),
    ("include_zero_iid", ["include", "--url", "https://gitlab.example/group/proj/-/merge_requests/0"], "invalid_mr_url"),
    ("exclude_credentials", ["exclude", "--url", "https://user:pass@gitlab.example/group/proj/-/merge_requests/7"],
     "url_credentials_forbidden"),
    ("disallowed_option", ["status", "--host", "gitlab.example"], "unexpected_auto_merge_option"),
    ("disable_limit_zero", ["disable", "--limit", "0"], "unexpected_auto_merge_option"),
    ("parse_error_extra_positional", ["status", "extra"], "invalid_cli_args"),
    ("parse_error_unknown_option", ["status", "--not-a-real-option"], "invalid_cli_args"),
]


def _cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    return code, json.loads(buf.getvalue().strip())


class AutoMergeInvalidPlanNoStateTests(unittest.TestCase):
    def _run_case(self, root: Path, name: str, argv: list[str]) -> tuple[int, dict]:
        state = root / name / "state"
        log = root / name / "log.jsonl"
        code, out = _cli(["auto-merge", *argv, "--plan", "--state-dir", str(state), "--log-file", str(log)])
        return code, out

    def test_invalid_plan_input_leaves_no_persistent_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, argv, error_code in INVALID_CASES:
                with self.subTest(label=label):
                    state = root / label / "state"
                    log = root / label / "log.jsonl"
                    code, out = _cli(["auto-merge", *argv, "--plan",
                                      "--state-dir", str(state), "--log-file", str(log)])
                    self.assertEqual(code, EXIT_INVALID, out)
                    self.assertFalse(out["ok"])
                    self.assertEqual(out["error"]["code"], error_code)
                    # No persistent state: neither the state directory, its lock
                    # file, nor any operations JSON may appear for a rejected run.
                    self.assertFalse(state.exists(), f"state dir created for {label}")
                    # The intended JSONL call log is still written.
                    self.assertTrue(log.exists(), f"JSONL log missing for {label}")
                    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
                    self.assertEqual(len(events), 1)
                    self.assertEqual(events[0]["command"], "auto-merge")
                    self.assertEqual(events[0]["status"], "error")

    def test_invalid_plan_does_not_reuse_another_ops_state_file(self) -> None:
        """A pre-existing state file must gain no operation record from invalid input."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            log = root / "log.jsonl"
            seed = {"schema": "t-gitlab-state/1", "operations": {"op-seed": {"op_id": "op-seed", "status": "completed"}}}
            state.mkdir()
            (state / "t-gitlab-state.json").write_text(json.dumps(seed), encoding="utf-8")
            before = (state / "t-gitlab-state.json").read_text(encoding="utf-8")
            code, out = _cli(["auto-merge", "history", "--limit", "501", "--plan",
                              "--state-dir", str(state), "--log-file", str(log)])
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual((state / "t-gitlab-state.json").read_text(encoding="utf-8"), before)

    def test_valid_plan_also_leaves_no_persistent_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            log = root / "log.jsonl"
            code, out = _cli(["auto-merge", "enable", "--host", "gitlab.example", "--project", "group/proj",
                              "--plan", "--state-dir", str(state), "--log-file", str(log)])
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["planned"])
            self.assertFalse(state.exists())
            events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["status"], "ok")

    def test_unknown_outcome_still_records_operation_state(self) -> None:
        """The no-state fix must not suppress recording genuine unknown outcomes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            log = root / "log.jsonl"
            boom = TGitlabError("bridge_unreachable", "Signed bridge unreachable", exit_code=EXIT_UNKNOWN)
            with mock.patch("t_gitlab.cli.execute_via_bridge", side_effect=boom):
                code, out = _cli(["auto-merge", "sync", "--state-dir", str(state), "--log-file", str(log)])
            self.assertEqual(code, EXIT_UNKNOWN, out)
            state_file = state / "t-gitlab-state.json"
            self.assertTrue(state_file.exists(), "unknown outcome must be recorded in state")
            data = json.loads(state_file.read_text(encoding="utf-8"))
            records = list(data["operations"].values())
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
