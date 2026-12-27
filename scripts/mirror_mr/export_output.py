"""Bounded ASCII-safe JSON stdout helpers for Lenovo MR export drivers.

Lenovo export drivers emit one compact JSON line to stdout.  Using
``ensure_ascii=True`` escapes all non-ASCII characters (such as Cyrillic) as
``\\uXXXX`` so they traverse PowerShell 5.1 and the LAN worker losslessly
regardless of console code page.  Payloads exceeding ``STDOUT_MAX_BYTES``
(matching ``--max-output 65536``) fail closed with a compact ``refused``
envelope instead of being truncated mid-JSON.
"""

from __future__ import annotations

import json
import sys
from typing import Callable

from mirror_mr_common import DETAIL_MAX

STDOUT_MAX_BYTES = 65536


def dumps_ascii(data: object) -> str:
    """Serialize *data* as compact ASCII-only JSON."""

    return json.dumps(data, ensure_ascii=True, separators=(",", ":"))


def _refused_payload(schema: str, reason: str, detail: str) -> str:
    return dumps_ascii({
        "schema": schema,
        "outcome": "refused",
        "reason": reason,
        "detail": detail,
    })


def _bounded_refused_payload(schema: str, reason: str, detail: str,
                            max_bytes: int) -> str:
    """Return a compact ``refused`` JSON payload within *max_bytes*."""

    clipped = detail[:DETAIL_MAX]
    payload = _refused_payload(schema, reason, clipped)
    if len(payload.encode("ascii")) <= max_bytes:
        return payload
    lo, hi = 0, len(clipped)
    best = _refused_payload(schema, reason, "")
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _refused_payload(schema, reason, clipped[:mid])
        if len(candidate.encode("ascii")) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def emit_refused(schema: str, reason: str, detail: str,
                 *, label: str = "mr export",
                 max_bytes: int = STDOUT_MAX_BYTES) -> None:
    """Print a compact ASCII-safe ``refused`` JSON envelope to stdout."""

    print(_bounded_refused_payload(schema, reason, detail, max_bytes))
    print(f"{label} refused: {reason}", file=sys.stderr)


def emit_result(result: dict, *, schema: str,
                max_bytes: int = STDOUT_MAX_BYTES,
                on_overflow: Callable[[], None] | None = None,
                label: str = "mr export") -> int:
    """Emit *result* as ASCII-only JSON if within *max_bytes*, else fail closed."""

    payload = dumps_ascii(result)
    size = len(payload.encode("ascii"))
    if size > max_bytes:
        if on_overflow is not None:
            on_overflow()
        emit_refused(
            schema,
            "stdout-limit-exceeded",
            f"export JSON {size} bytes exceeds {max_bytes}-byte stdout limit",
            label=label,
            max_bytes=max_bytes,
        )
        return 1
    print(payload)
    return 0
