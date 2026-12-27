"""Shared fixtures for offline auto-merge CLI regression tests.

Holds the scripts/ bootstrap, the CLI runner helper, the JSONL log reader and
the common t_gitlab symbols used by the recovery and redaction test modules.
No live calls are made.
"""

from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab import LOG_SCHEMA_VERSION, SCHEMA_VERSION  # noqa: E402
if __package__:
    from .gitlab_fakes import isolated_timings
else:
    from gitlab_fakes import isolated_timings

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitlabError  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402

MR_URL = "https://gitlab.example/group/project/-/merge_requests/7"


def _cli(argv: list[str]) -> tuple[int, dict, str]:
    buf = io.StringIO()
    with isolated_timings(), redirect_stdout(buf):
        code = main(argv)
    text = buf.getvalue()
    return code, json.loads(text.strip()), text


def _read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
