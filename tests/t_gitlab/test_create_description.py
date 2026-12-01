import json
import tempfile
import unittest
from pathlib import Path

from test_mr_and_review_flows import FakeLifecycleAPI, GitLabClient, SHA_A, _cli
from t_gitlab.bridge_stage import build_lenovo_argv


DESCRIPTION = "  описание\r\nbody\r\n"


class DescriptionAPI(FakeLifecycleAPI):
    """Serve an independent single-MR response after accepting the POST."""

    def __init__(self, observed):
        super().__init__()
        self.observed = observed

    def __call__(self, argv, **kwargs):
        response = super().__call__(argv, **kwargs)
        method, path, _ = self.calls[-1]
        if method == "GET" and path.endswith("/merge_requests/15"):
            data = json.loads(response.stdout)
            if self.observed is None:
                data.pop("description", None)
            else:
                data["description"] = self.observed
            response.stdout = json.dumps(data)
        return response


class CreateDescriptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "description.txt"
        self.path.write_bytes(DESCRIPTION.encode())
        self.options = ["--op-id", "create-proof", "--state-dir", str(self.root / "state"),
                        "--log-file", str(self.root / "calls.jsonl")]
        self.create = ["create-mr", "--host", "gitlab.corp.internal", "--project", "org/svc",
                       "--source-branch", "feat/ep", "--expected-sha", SHA_A, "--title", "feat: add endpoint"]

    def test_resume_reads_single_mr_and_verifies_exact_text_without_a_second_post(self):
        api = DescriptionAPI("DIFFERENT")
        client = GitLabClient(runner=api)
        code, result = _cli([*self.create, "--description-file", str(self.path), *self.options], client)
        self.assertNotEqual(code, 0)
        self.assertEqual(result["error"]["code"], "create_mr_readback_mismatch")
        posts = [body for method, _, body in api.calls if method == "POST"]
        self.assertEqual([body["description"] for body in posts], [DESCRIPTION])

        # A list result matching the request cannot stand in for a fresh single-MR read.
        api.existing_mrs = [{"iid": 15, "description": DESCRIPTION}]
        self.path.unlink()
        for observed in (DESCRIPTION.strip(), None, DESCRIPTION):
            with self.subTest(observed=observed):
                api.observed = observed
                api.calls.clear()
                code, result = _cli(["resume", *self.options], client)
                self.assertEqual({method for method, _, _ in api.calls}, {"GET"})
                self.assertTrue(any(path.endswith("/merge_requests/15") for _, path, _ in api.calls))
                self.assertEqual(result.get("verified", False), observed == DESCRIPTION)
                self.assertEqual(code == 0, observed == DESCRIPTION)

    def test_existing_mr_compares_the_actual_single_mr_text(self):
        api = DescriptionAPI(DESCRIPTION.strip())
        api.existing_mrs = [{"iid": 15, "description": DESCRIPTION}]
        code, result = _cli([*self.create, "--description-file", str(self.path), *self.options],
                            GitLabClient(runner=api))
        self.assertEqual(code, 0)
        self.assertTrue(result["already_exists"])
        self.assertIn("description", [d["field"] for d in result["differences"]])
        self.assertTrue(all(method == "GET" for method, _, _ in api.calls))

    def test_new_mr_verifies_an_exact_multiline_description(self):
        api = DescriptionAPI(DESCRIPTION)
        code, result = _cli([*self.create, "--description-file", str(self.path), *self.options],
                            GitLabClient(runner=api))
        self.assertEqual(code, 0)
        self.assertTrue(result["verified"])
        self.assertFalse(result["already_exists"])

    def test_staged_description_preserves_bytes_and_explicit_empty_file(self):
        share = self.root / "Dell"
        worker = self.root / "Lenovo"
        cfg = {"shared_dell_dir": str(share), "shared_lenovo_dir": str(worker),
               "lenovo_checkout": str(worker / "checkout"), "lenovo_python": "python"}
        for expected in (DESCRIPTION, ""):
            with self.subTest(expected=expected):
                params = {"description": expected, "explicit_empty_description": expected == ""}
                staged = []
                argv, _ = build_lenovo_argv("create-mr", params, cfg, "create-proof", staged_out=staged)
                local, = staged
                path = Path(argv[argv.index("--description-file") + 1])
                self.assertEqual(path.relative_to(worker), local.relative_to(share))
                self.assertEqual(local.read_bytes(), expected.encode())

    def test_explicit_empty_is_sent_and_needs_readback(self):
        api = DescriptionAPI(None)
        self.path.write_bytes(b"")
        code, result = _cli([*self.create, "--description-file", str(self.path), *self.options],
                            GitLabClient(runner=api))
        post, = [body for method, _, body in api.calls if method == "POST"]
        self.assertEqual(post["description"], "")
        self.assertNotEqual(code, 0)
        self.assertEqual(result["error"]["code"], "create_mr_readback_mismatch")

    def test_omitted_description_remains_optional(self):
        api = DescriptionAPI(None)
        code, result = _cli([*self.create, *self.options], GitLabClient(runner=api))
        post, = [body for method, _, body in api.calls if method == "POST"]
        self.assertNotIn("description", post)
        self.assertEqual(code, 0)
        self.assertTrue(result["verified"])
