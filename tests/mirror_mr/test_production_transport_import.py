import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ProductionTransportImportTest(unittest.TestCase):
    def test_loaders_from_isolated_foreign_directory(self):
        scripts = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
        program = r'''
import importlib.util
import subprocess
import sys
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("exporter", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
get = module.load_transport()
from t_gitlab.gitlab_client import GitLabClient
with patch.object(GitLabClient, "_run_subprocess", return_value=subprocess.CompletedProcess([], 0, '{"id":7}', '')) as run:
    assert get("example.invalid", "/projects/7") == {"id": 7}
    run.assert_called_once_with(["dp", "glab", "api", "--hostname", "example.invalid", "--method", "GET", "projects/7"])
'''
        env = os.environ.copy()
        env.pop("MIRROR_FIXTURE_GITLAB", None)
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as cwd:
            for name in ("lenovo_mr_export.py", "lenovo_mr_history_export.py"):
                with self.subTest(name=name):
                    subprocess.run([sys.executable, "-I", "-c", program, str(scripts / name)],
                                   cwd=cwd, env=env, check=True)


if __name__ == "__main__":
    unittest.main()
