"""Retry/resume action construction and request pinning for transfer-review."""

from __future__ import annotations

from typing import Any

from .models import TGitlabError, build_next_actions, parse_mr_url, validate_sha


def pin_transfer_params(params: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """Pin effective destination and revision into request params.

    A marker-derived or snapshot-derived destination/revision must have the same
    canonical request identity as an explicit retry with --url/--expected-sha.
    """
    pinned = dict(params)
    mr_url = snapshot.get("mr_url") or pinned.get("url")
    if isinstance(mr_url, str) and mr_url.strip():
        pinned["url"] = parse_mr_url(mr_url)["url"]
    expected_sha = snapshot.get("expected_sha") or pinned.get("expected_sha")
    if isinstance(expected_sha, str) and expected_sha.strip():
        pinned["expected_sha"] = validate_sha(expected_sha.strip(), "expected_sha")
    return pinned


def _next_action_resume(op_id: str | None, reason: str) -> dict[str, Any]:
    clean_id = op_id.strip() if isinstance(op_id, str) and op_id.strip() else None
    if not clean_id:
        return {"kind": "resume", "command": "t-gitlab resume --op-id <op-id>",
                "reason": reason, "args": {}}
    return {"kind": "resume", "command": f"t-gitlab resume --op-id {clean_id}",
            "reason": reason, "args": {"op_id": clean_id}}


def _next_action_retry(params: dict[str, Any], snapshot: dict[str, Any], *, op_id: str | None = None) -> dict[str, Any]:
    from .transfer_review_evidence import input_bytes_sha256, normalize_input_sha256
    from .validate import ps_quote

    clean_id = op_id.strip() if isinstance(op_id, str) and op_id.strip() else None
    if not clean_id:
        return _next_action_resume(None, "Retry needs the original --op-id; resume read-only with that operation first")
    pr = snapshot.get("pr") if snapshot.get("pr") is not None else params.get("pr")
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        return _next_action_resume(clean_id, "Retry binding has no valid PR number; resume read-only first")
    mr_url = snapshot.get("mr_url") or params.get("url")
    expected_sha = snapshot.get("expected_sha") or params.get("expected_sha")
    if not isinstance(mr_url, str) or not mr_url.strip():
        return _next_action_resume(clean_id, "Retry binding is missing the pinned MR destination; resume read-only first")
    if not isinstance(expected_sha, str) or not expected_sha.strip():
        return _next_action_resume(clean_id, "Retry binding is missing the reviewed revision; resume read-only first")
    try:
        canonical_url = parse_mr_url(mr_url)["url"]
        pinned_sha = validate_sha(expected_sha.strip(), "expected_sha")
    except TGitlabError:
        return _next_action_resume(clean_id, "Retry binding has an invalid destination or revision; resume read-only first")

    args: dict[str, Any] = {"pr": pr, "apply": True, "op_id": clean_id}
    parts = ["t-gitlab", "transfer-review", "--pr", str(pr), "--apply", "--op-id", clean_id]
    repo = params.get("repo")
    input_file = params.get("input_file")
    source_live = snapshot.get("source") == "live-github" or bool(params.get("input_file_prestaged"))
    file_mode = not source_live and bool(input_file)
    if file_mode:
        input_file_text = str(input_file)
        supplied_digest = params.get("input_sha256")
        try:
            actual_digest = input_bytes_sha256(input_file_text)
            if isinstance(supplied_digest, str) and supplied_digest.strip():
                bound_digest = normalize_input_sha256(supplied_digest)
                if actual_digest != bound_digest:
                    return _next_action_resume(clean_id, "Transfer-review input file no longer matches its bound digest; resume read-only first")
            else:
                bound_digest = actual_digest
        except TGitlabError:
            return _next_action_resume(clean_id, "Transfer-review input file binding is unavailable; resume read-only first")
        args["input_file"] = input_file_text
        args["input_sha256"] = bound_digest
        parts.extend(["--input-file", ps_quote(input_file_text)])
        if isinstance(repo, str) and repo.strip():
            args["repo"] = repo
            parts.extend(["--repo", ps_quote(repo)])
        parts.extend(["--input-sha256", ps_quote(bound_digest)])
    else:
        if not isinstance(repo, str) or not repo.strip():
            return _next_action_resume(clean_id, "Retry binding is missing --repo for the live GitHub source; resume read-only first")
        args["repo"] = repo
        parts.extend(["--repo", ps_quote(repo)])
    args["url"] = canonical_url
    parts.extend(["--url", ps_quote(canonical_url)])
    args["expected_sha"] = pinned_sha
    parts.extend(["--expected-sha", ps_quote(pinned_sha)])
    return {
        "kind": "retry",
        "command": " ".join(parts),
        "reason": "Retry only missing comments with the same op-id, source, pinned destination, and reviewed revision",
        "args": args,
    }


def rewrite_bridge_retry_actions(
    receipt: dict[str, Any], *, op_id: str, record: dict[str, Any]
) -> dict[str, Any]:
    """Rebuild a partial retry action on Dell from original Dell inputs and pinned result identity."""
    if not isinstance(receipt, dict) or receipt.get("command") != "transfer-review":
        return receipt
    actions = receipt.get("next_actions")
    if not isinstance(actions, list) or not any(isinstance(a, dict) and a.get("kind") == "retry" for a in actions):
        return receipt
    original = record.get("params") if isinstance(record.get("params"), dict) else {}
    pre = record.get("pre_write") if isinstance(record.get("pre_write"), dict) else {}
    frozen_dest = pre.get("destination")
    if isinstance(frozen_dest, dict):
        frozen_dest = frozen_dest.get("mr_url")
    frozen_dest = frozen_dest or pre.get("mr_url")
    frozen_sha = pre.get("expected_sha")
    mr_url = receipt.get("mr_url") or frozen_dest or original.get("url")
    expected_sha = receipt.get("expected_sha") or frozen_sha or original.get("expected_sha")
    conflict = False
    try:
        if isinstance(frozen_dest, str) and frozen_dest.strip() and isinstance(mr_url, str) and mr_url.strip():
            if parse_mr_url(frozen_dest)["url"] != parse_mr_url(mr_url)["url"]:
                conflict = True
        if (isinstance(frozen_sha, str) and frozen_sha.strip() and isinstance(expected_sha, str) and expected_sha.strip()
                and validate_sha(frozen_sha, "frozen expected_sha") != validate_sha(expected_sha, "expected_sha")):
            conflict = True
    except TGitlabError:
        conflict = True
    retry_params = dict(original)
    if conflict:
        mr_url = None
        expected_sha = None
        retry_params.pop("url", None)
        retry_params.pop("expected_sha", None)
    source = ("live-github" if retry_params.get("input_file_prestaged")
              or (not retry_params.get("input_file") and retry_params.get("repo")) else "input-file")
    snapshot = {
        "pr": receipt.get("pr") if isinstance(receipt.get("pr"), int) and not isinstance(receipt.get("pr"), bool) else retry_params.get("pr"),
        "mr_url": mr_url,
        "expected_sha": expected_sha,
        "source": source,
    }
    rebuilt = _next_action_retry(retry_params, snapshot, op_id=op_id)
    updated = dict(receipt)
    updated["next_actions"] = build_next_actions([
        rebuilt if isinstance(action, dict) and action.get("kind") == "retry" else action
        for action in actions
    ])
    return updated
