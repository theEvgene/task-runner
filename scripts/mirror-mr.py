#!/usr/bin/env python3
"""Shortcut wrapper for ``scripts/mirror_mr/mirror_mr.py`` (same CLI)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "mirror_mr"))

import mirror_mr  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(mirror_mr.dispatch())
