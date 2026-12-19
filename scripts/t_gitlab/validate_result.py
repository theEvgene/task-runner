"""Render validated parameters into replayable PowerShell-safe next actions."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from . import validate as validate_mod
from .models import EXIT_INVALID, TGitlabError, validate_op_id
from .validate import _INLINE_SAFE_MAX, _INLINE_UNSAFE_CHARS, _TEXT_PAIRS, ps_quote

def build_validate_result(
    target: str,
    vp: dict[str, Any],
    args: argparse.Namespace,
    state_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return bounded validated_params plus PowerShell-safe, replayable next_action from any cwd."""
    out_vp = dict(vp)
    if getattr(args, "op_id", None) and "op_id" not in out_vp:
        out_vp["op_id"] = validate_op_id(args.op_id)
    compact_args: dict[str, Any] = {}
    parts = ["t-gitlab", target]
    if target == "auto-merge" and out_vp.get("action"):
        action = str(out_vp["action"])
        parts.append(action)
        compact_args["action"] = action
    if isinstance(out_vp.get("url"), list):
        for url in out_vp["url"]:
            parts.extend(["--url", ps_quote(str(url))])
        compact_args["urls"] = list(out_vp["url"])

    for key, flag in (
        ("url", "--url"),
        ("commit", "--commit"),
        ("host", "--host"),
        ("project", "--project"),
        ("source_branch", "--source-branch"),
        ("target_branch", "--target-branch"),
        ("discussion_id", "--discussion-id"),
        ("note_id", "--note-id"),
        ("handle", "--handle"),
        ("op_id", "--op-id"),
        ("path", "--path"),
        ("pr", "--pr"),
        ("repo", "--repo"),
        ("expected_sha", "--expected-sha"),
        ("discussion_sha256", "--discussion-sha256"),
        ("decisions_file", "--decisions-file"),
        ("decisions_sha256", "--decisions-sha256"),
        ("expected_pipeline_id", "--expected-pipeline-id"),
        ("profile_file", "--profile-file"),
        ("profile_sha256", "--profile-sha256"),
        ("input_sha256", "--input-sha256"),
        ("reconcile_b64", "--reconcile-b64"),
    ):
        val = out_vp.get(key)
        if key == "url" and isinstance(val, list):
            continue
        if val is not None and val != "":
            sval = str(val)
            parts.extend([flag, ps_quote(sval)])
            compact_args[key] = sval

    for key, flag in (("job_id", "--job-id"), ("new_line", "--new-line"), ("chunk", "--chunk"), ("max_mrs", "--max-mrs"), ("max_polls", "--max-polls"), ("interval_seconds", "--interval-seconds"), ("limit", "--limit")):
        if out_vp.get(key) is not None:
            parts.extend([flag, str(out_vp[key])])
            compact_args[key] = out_vp[key]

    if out_vp.get("position") is not None:
        compact_args["position"] = out_vp["position"]
        pos_file = getattr(args, "position_file", None)
        if pos_file:
            abs_pos = str(Path(pos_file).resolve())
            parts.extend(["--position-file", ps_quote(abs_pos)])
            compact_args["position_file"] = abs_pos
        else:
            pos_json = json.dumps(out_vp["position"], ensure_ascii=True, separators=(",", ":"))
            pos_b64 = base64.urlsafe_b64encode(pos_json.encode("utf-8")).decode("ascii")
            parts.extend(["--position-b64", pos_b64])
            compact_args["position_b64"] = pos_b64

    if out_vp.get("image_file"):
        abs_img = str(Path(str(out_vp["image_file"])).resolve())
        out_vp["image_file"] = abs_img
        parts.extend(["--image-file", ps_quote(abs_img)])
        compact_args["image_file"] = abs_img

    if out_vp.get("reconcile_file"):
        abs_rec = str(Path(str(out_vp["reconcile_file"])).resolve())
        out_vp["reconcile_file"] = abs_rec
        parts.extend(["--reconcile-file", ps_quote(abs_rec)])
        compact_args["reconcile_file"] = abs_rec

    if out_vp.get("input_file"):
        abs_in = str(Path(str(out_vp["input_file"])).resolve())
        out_vp["input_file"] = abs_in
        parts.extend(["--input-file", ps_quote(abs_in)])
        compact_args["input_file"] = abs_in

    if target == "set-draft":
        parts.append("--draft" if out_vp.get("draft") else "--ready")
        compact_args["draft"] = bool(out_vp.get("draft"))
        compact_args["ready"] = bool(out_vp.get("ready"))
    elif target == "create-mr":
        parts.append("--draft" if out_vp.get("draft") else "--ready")
        compact_args["draft"] = bool(out_vp.get("draft"))
        compact_args["ready"] = bool(out_vp.get("ready"))
    elif target == "resolve":
        parts.append("--unresolve" if out_vp.get("unresolve") else "--resolved")
        compact_args["resolved"] = bool(out_vp.get("resolved"))
        compact_args["unresolve"] = bool(out_vp.get("unresolve"))
    elif target == "merge-mr":
        squash = out_vp.get("squash")
        parts.append("--no-squash" if squash is False else "--squash")
        parts.append("--remove-source-branch" if out_vp.get("remove_source_branch") else "--keep-source-branch")
        compact_args["squash"] = bool(squash)
        compact_args["no_squash"] = not bool(squash)
        compact_args["remove_source_branch"] = bool(out_vp.get("remove_source_branch"))
        compact_args["keep_source_branch"] = bool(out_vp.get("keep_source_branch"))

    for bkey, bflag in (
        ("require_approval", "--require-approval"),
        ("safe_to_retry", "--safe-to-retry"),
        ("unresolved", "--unresolved"),
        ("include_system", "--include-system"),
        ("include_non_resolvable", "--include-non-resolvable"),
        ("allow_resolved", "--allow-resolved"),
        ("attempt_summary", "--attempt-summary"),
        ("observe_only", "--observe-only"),
        ("resolve_discussions", "--resolve-discussions"),
    ):
        if out_vp.get(bkey):
            parts.append(bflag)
            compact_args[bkey] = True

    for k, file_attr in _TEXT_PAIRS:
        src_file = getattr(args, file_attr, None)
        if src_file is not None:
            try:
                raw_bytes = Path(src_file).read_bytes()
            except OSError as exc:
                raise TGitlabError("file_read_error", f"Cannot read --{k}-file {src_file}: {exc}", exit_code=EXIT_INVALID) from exc
            abs_file = str(Path(src_file).resolve())
            digest = hashlib.sha256(raw_bytes).hexdigest()
            out_vp.pop(k, None)
            out_vp[file_attr] = abs_file
            out_vp[f"{k}_bytes"] = len(raw_bytes)
            out_vp[f"{k}_sha256"] = digest
            parts.extend([f"--{k}-file", ps_quote(abs_file)])
            compact_args[file_attr] = abs_file
            compact_args[f"{k}_bytes"] = len(raw_bytes)
            compact_args[f"{k}_sha256"] = digest
        elif k in out_vp and out_vp[k] is not None:
            val = str(out_vp[k])
            if k == "description" and val == "" and not out_vp.get("explicit_empty_description"):
                continue
            safe_inline = len(val) <= _INLINE_SAFE_MAX and val.isascii() and not val.endswith("\\") and not any(c in _INLINE_UNSAFE_CHARS for c in val)
            if safe_inline:
                parts.append(f"--{k}={ps_quote(val)}")
                compact_args[k] = val
            else:
                raw_bytes = val.encode("utf-8")
                digest = hashlib.sha256(raw_bytes).hexdigest()
                try:
                    abs_file = validate_mod._materialize_validated_text(state_dir, k, raw_bytes, digest)
                except OSError as exc:
                    raise TGitlabError("file_write_error", f"Cannot save validated {k}: {exc}", exit_code=EXIT_INVALID) from exc
                out_vp.pop(k, None)
                out_vp[file_attr] = abs_file
                out_vp[f"{k}_bytes"] = len(raw_bytes)
                out_vp[f"{k}_sha256"] = digest
                parts.extend([f"--{k}-file", ps_quote(abs_file)])
                compact_args[file_attr] = abs_file
                compact_args[f"{k}_bytes"] = len(raw_bytes)
                compact_args[f"{k}_sha256"] = digest

    if out_vp.get("plan"):
        parts.append("--plan")
    elif target == "transfer-review" and out_vp.get("apply"):
        parts.append("--apply")
        compact_args["apply"] = True

    return out_vp, {
        "kind": target,
        "command": " ".join(parts),
        "reason": "Validated inputs ready to execute",
        "args": compact_args,
    }
