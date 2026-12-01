import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.cli import main

URL = "https://gitlab.example/team/app/-/merge_requests/7"
SHA = "a" * 40


class Client:
    def __init__(self, variant=""):
        self.variant = variant
        self.reads = 0

    def get(self, host, path):
        if "/merge_requests/" in path:
            self.reads += 1
            return {"state": "closed" if self.variant == "closed" else "opened", "source_project_id": 8, "source_branch": "feature/x", "sha": "b" * 40 if self.variant == "drift" and self.reads == 2 else SHA}
        if "/repository/branches/" in path:
            return {"name": "feature/x", "commit": {"id": "b" * 40 if self.variant == "tip" else SHA}}
        return {"id": 9 if self.variant == "mapping" and "%2F" in path else 8, "path_with_namespace": "fork/app"}


class SourceIdentityTests(unittest.TestCase):
    def test_cli_proves_fork_and_rejects_drift(self):
        for variant in ("", "closed", "drift", "tip", "mapping"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = main(["source-identity", "--url", URL, "--mode", "lenovo-local", "--state-dir", tmp], client=Client(variant))
                result = json.loads(out.getvalue())
                self.assertEqual(code == 0, variant == "")
                if not variant:
                    self.assertEqual((result["project"], result["source_branch"], result["head"]), ("fork/app", "feature/x", SHA))


if __name__ == "__main__":
    unittest.main()
