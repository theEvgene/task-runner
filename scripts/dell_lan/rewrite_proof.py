"""Exact rewritten-history proof for one signed branch publish.

A rewritten publish names the prepared artifact, the reviewed plan, and the
exact old, base and tree it replaces. Every field is a full SHA and the proof
must agree with the remote and base the caller already declared, so a stale or
mismatched tuple is refused before any request leaves Dell.
"""

from __future__ import annotations

import re

from dell_lan_common import Stop

_HEX = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
FIELDS = ("artifact_sha256", "plan_sha256", "expected_old_sha", "expected_base_sha",
          "tree_sha")


def validate(args, authorized: list[str], remote: str | None) -> tuple[str, dict | None]:
    """Return ``(history, rewrite proof)`` for one publish request."""
    history = getattr(args, "history", "fast-forward") or "fast-forward"
    if history not in ("fast-forward", "rewritten"):
        raise Stop("usage", code=2, detail="--history must be fast-forward or rewritten")
    fields = {name: (getattr(args, f"rewrite_{name}", None) or "").lower()
              for name in FIELDS}
    if history != "rewritten":
        if any(fields.values()):
            raise Stop("usage", code=2, detail="rewrite proof requires --history rewritten")
        return history, None
    if "publish-rewrite" not in authorized:
        raise Stop("usage", code=2,
                   detail="rewritten history requires publish-rewrite authorization")
    for name, value in fields.items():
        if not (_DIGEST if name.endswith("sha256") else _HEX).fullmatch(value):
            raise Stop("usage", code=2, detail=f"--rewrite-{name.replace('_', '-')} is invalid")
    if (remote != fields["expected_old_sha"]
            or args.expected_base.lower() != fields["expected_base_sha"]):
        raise Stop("usage", code=2,
                   detail="rewrite proof must match --expected-remote-sha and --expected-base")
    return history, fields
