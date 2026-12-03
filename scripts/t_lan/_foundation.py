"""Canonical repo module bindings for lan_bridge and dell_lan."""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
LAN_BRIDGE_DIR = SCRIPTS_DIR / "lan_bridge"
DELL_LAN_DIR = SCRIPTS_DIR / "dell_lan"

for _dep in (LAN_BRIDGE_DIR, DELL_LAN_DIR):
    dep_str = str(_dep)
    if dep_str not in sys.path:
        sys.path.insert(0, dep_str)

import lan_bridge as bridge  # noqa: E402
import managed_write  # noqa: E402
import shell_command as shell_cmd  # noqa: E402
import syntax as bridge_syntax  # noqa: E402
import wait as bridge_wait  # noqa: E402

__all__ = [
    "bridge",
    "bridge_syntax",
    "bridge_wait",
    "managed_write",
    "shell_cmd",
]
