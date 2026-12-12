"""Read-only, bounded presentation evidence for the queue screen."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path


def read_record(bridge, queue, folder, job_id, key, kind, listed=False):
    """Return payload, exact observed envelope digest and proof."""
    try:
        raw = bridge.read(str(queue / folder), job_id)
        payload = bridge.open_envelope(raw, key, kind, job_id)
    except bridge.JobNotFoundError:
        return None, None, "unverifiable" if listed else "absent"
    except (OSError, ValueError, bridge.BridgeError):
        return None, None, "unverifiable"
    return payload, hashlib.sha256(raw).hexdigest(), "signed"


def iso_utc(value):
    """Never emit an arbitrary signed string as a timestamp."""
    if not isinstance(value, str) or not 11 <= len(value) <= 64:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            return None
        return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError, OSError):
        return None


def timestamp(path: Path, field=None, value=None):
    observed = iso_utc(value)
    if observed is not None and field is not None:
        return {"timestamp": observed, "timestampSource": field}
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        return {"timestamp": modified.isoformat(timespec="microseconds"),
                "timestampSource": "mtime"}
    except (OSError, ValueError, OverflowError):
        return {"timestamp": None, "timestampSource": "unknown"}


def release_matches(release, claim, job_id, job_digest, result_digest):
    """Observer-side release proof: the same job, owner, generation and result.

    Caller already authenticated all envelopes and validated the claim against
    the exact job bytes using job_claim.claim_matches. Worker-derived resources
    are not independently derivable here; compare the signed claim resource set.
    """
    if not isinstance(release, dict) or not isinstance(claim, dict):
        return False
    owner = release.get("owner")
    resources = claim.get("resources")
    return (job_digest is not None and result_digest is not None
            and release.get("schema") == "lenovo-job-release/1"
            and release.get("kind") == "release" and release.get("id") == job_id
            and release.get("generation") == claim.get("generation")
            and isinstance(owner, dict) and type(owner.get("pid")) is int
            and owner == claim.get("owner")
            and isinstance(resources, list) and all(isinstance(r, str) for r in resources)
            and release.get("resources") == resources
            and release.get("job_envelope_sha256") == job_digest
            and release.get("result_envelope_sha256") == result_digest)
