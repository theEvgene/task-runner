"""Canonical repo module bindings for lan_bridge, lenovo_worker, and dell_lan."""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
LAN_BRIDGE_DIR = SCRIPTS_DIR / "lan_bridge"
LENOVO_WORKER_DIR = SCRIPTS_DIR / "lenovo_worker"
DELL_LAN_DIR = SCRIPTS_DIR / "dell_lan"

for _dep in (LAN_BRIDGE_DIR, LENOVO_WORKER_DIR, DELL_LAN_DIR):
    dep_str = str(_dep)
    if dep_str not in sys.path:
        sys.path.insert(0, dep_str)

import job_claim  # noqa: E402
import job_ownership  # noqa: E402
import job_payload  # noqa: E402
import job_reconciliation  # noqa: E402
import lan_bridge as bridge  # noqa: E402
import launch as worker_launch  # noqa: E402
import proc as worker_proc  # noqa: E402
import reasons as worker_reasons  # noqa: E402
import shell_command as shell_cmd  # noqa: E402
import syntax as bridge_syntax  # noqa: E402
import wait as bridge_wait  # noqa: E402
import worker as lenovo_worker  # noqa: E402

__all__ = [
    "bridge",
    "bridge_syntax",
    "bridge_wait",
    "job_claim",
    "job_ownership",
    "job_payload",
    "job_reconciliation",
    "lenovo_worker",
    "shell_cmd",
    "worker_launch",
    "worker_proc",
    "worker_reasons",
]
