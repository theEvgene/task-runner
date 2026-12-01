"""Durable, single-writer identity for one branch publication intent.

The binding digest covers the task intent (worktree, pinned SHAs, branch
names, Lenovo paths, queue/share/receipt locations). Retired keys
(``lenovo_flow_dir``) are excluded so an upgraded config keeps the same
intent: a legacy journal that differs only by retired keys is adopted
under the same job id without a second submit. Anything else that moves
the intent (commit, base, branch, project, ...) fails closed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from t_gitlab.state import _acquire_file_lock
from dell_lan_common import Stop

#: Config keys that name a retired external flow. They never change the
#: publication intent and are excluded from the binding digest, so a
#: config that drops them still binds the same operation.
RETIRED_CONFIG_KEYS = frozenset({"lenovo_flow_dir"})

#: Intent fields whose change rejects same-job recovery outright. The
#: detail names the moved field so the operator re-pins it explicitly.
CRITICAL_INTENT_KEYS = (
    "worktree", "commit", "base", "branch", "target_branch", "host",
    "project", "dialect", "lenovo_skill_dir", "lenovo_driver_dir",
    "lenovo_python", "lenovo_checkout", "lenovo_worktree", "queue",
    "shared", "receipt_dir", "key_file", "key_format", "reviewed_commit",
    "expected_previous", "expected_remote_sha", "isolated_push",
)

OPERATION_SCHEMA = "branch-operation/1"


def intent_of(config):
    return {key: value for key, value in config.items()
            if key not in ("operation_id", "fetch_timeout")
            and key not in RETIRED_CONFIG_KEYS
            and not (key == "isolated_push" and value is False)}


def binding(config):
    intent = intent_of(config)
    raw = json.dumps(intent, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False).encode("utf8")
    digest = hashlib.sha256(raw).hexdigest()
    operation = str(config.get("operation_id") or digest)
    if not operation or len(operation) > 256:
        raise Stop("operation-id-invalid", code=2)
    return hashlib.sha256(operation.encode("utf8")).hexdigest(), digest


def write_record(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.branch-operation-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as handle:
            json.dump(data, handle, sort_keys=True, separators=(',', ':'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)


@contextlib.contextmanager
def locked(config):
    operation, digest = binding(config)
    directory = Path(config["receipt_dir"])
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"branch-operation-{operation}.json"
    with _acquire_file_lock(directory / f".branch-operation-{operation}.lock"):
        record = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
        if record is not None and record.get("binding") != digest:
            record = _reconcile_legacy(path, record, intent_of(config), digest)
        if record is None:
            record = _adopt_legacy(directory, path, intent_of(config))
        if record is not None and record.get("binding") != digest:
            raise Stop("operation-intent-mismatch", code=2)
        yield path, digest, record


def _critical_moves(old_intent, new_intent):
    moves = []
    for key in CRITICAL_INTENT_KEYS:
        if old_intent.get(key) != new_intent.get(key):
            moves.append(key)
    return moves


def _reconcile_legacy(path, record, intent, digest):
    """Adopt a legacy journal that differs only by retired keys.

    A record that already stores its intent is adopted (same job id, no
    resubmit) only when every critical field still matches; the stored
    binding and intent migrate forward under the lock. A journal that
    cannot prove equivalence fails closed and names the original job id
    so the operator resumes it explicitly with ``--job-id``.
    """

    old_intent = record.get("intent")
    if not isinstance(old_intent, dict):
        job_id = record.get("jobId")
        raise Stop(
            "operation-intent-mismatch", code=2,
            detail=(
                "legacy journal cannot prove equivalence "
                f"(stored digest predates intent pinning; original job "
                f"{job_id}); resume the same signed job explicitly with "
                f"--job-id {job_id} (read-only readback, never a resubmit)"),
        )
    moves = _critical_moves(old_intent, intent)
    if moves:
        names = ", ".join(moves)
        changed = [key for key in ("commit", "base", "branch", "project")
                   if key in moves]
        raise Stop(
            "operation-intent-mismatch", code=2,
            detail=(
                f"task intent moved ({names}); refusing same-job recovery"
                + (f" (pinned SHA/project/branch changed: "
                   f"{', '.join(changed)})" if changed else "")
                + "; fix the config or start a new operation id"),
        )
    record["binding"] = digest
    record["intent"] = intent
    write_record(path, record)
    return record


def _adopt_legacy(directory, path, intent):
    """Adopt only a uniquely proven journal; uncertain journals block publication."""
    matches = []
    uncertain = []
    for candidate in sorted(directory.glob("branch-operation-*.json")):
        if candidate == path:
            continue
        try:
            other = json.loads(candidate.read_text(encoding="utf8"))
        except (OSError, ValueError):
            uncertain.append({"journal": str(candidate)})
            continue
        if not isinstance(other, dict) or other.get("schema") != OPERATION_SCHEMA:
            uncertain.append({"journal": str(candidate)})
            continue
        old_intent = other.get("intent")
        if isinstance(old_intent, dict):
            old_intent = intent_of(old_intent)
            differing = any(key in old_intent and old_intent[key] != value
                            for key, value in intent.items())
            if differing:
                continue
            if old_intent == intent:
                matches.append(other)
            else:
                uncertain.append({"journal": str(candidate), "jobId": other.get("jobId")})
        elif _legacy_request_matches(other, intent) != "different":
            uncertain.append({"journal": str(candidate), "jobId": other.get("jobId")})
    if uncertain or len(matches) > 1:
        candidates = uncertain + [{"jobId": item.get("jobId")} for item in matches]
        error = Stop("operation-intent-mismatch", code=2,
                     detail="resume the original signed job with --job-id for read-only readback")
        error.candidates = candidates
        raise error
    if matches:
        record = dict(matches[0])
        write_record(path, {**record, "binding": binding_from_intent(intent), "intent": intent})
        return json.loads(path.read_text(encoding="utf8"))
    return None


def _legacy_request_matches(record, intent):
    """Classify the available request evidence as match, different, or unknown."""
    try:
        request_path = record.get("request")
        if not request_path:
            return "unknown"
        request = json.loads(Path(str(request_path)).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return "unknown"
    if not isinstance(request, dict):
        return "unknown"
    pairs = (("branch", "branch"), ("expectedCommit", "commit"),
             ("targetBranch", "target_branch"), ("host", "host"),
             ("project", "project"))
    complete = True
    for old_key, new_key in pairs:
        old, new = request.get(old_key), intent.get(new_key)
        if old in (None, "") or new in (None, ""):
            complete = False
        elif str(old) != str(new):
            return "different"
    return "match" if complete else "unknown"


def binding_from_intent(intent):
    raw = json.dumps(intent, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False).encode("utf8")
    return hashlib.sha256(raw).hexdigest()
