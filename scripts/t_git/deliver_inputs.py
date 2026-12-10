"""Inputs read before one Dell-to-Lenovo step is built.

The proven base ref names the branch, and an owner receipt is read back from
disk without inventing a second parser at each call site.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def base_branch(prep: dict[str, Any]) -> str:
    """The full branch name the proven base ref advertises.

    ``refs/heads/team/main`` names the branch ``team/main``: only the
    ``refs/heads/`` prefix is stripped, so a nested branch keeps every path
    segment. A top-level or ``base_prepare.target_branch`` that names a
    different branch is contradictory input and is refused by
    ``validate_config`` before any ref is touched.
    """

    return str(prep["ref_full"])[len("refs/heads/"):]


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None
