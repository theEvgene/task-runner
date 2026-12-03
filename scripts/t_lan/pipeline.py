"""Post-publication ordered short-step pipeline with individual verification and stop-on-failure."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .bridge_ops import run_short_job
from .models import EXIT_FAILED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TLanError, build_next_actions, validate_step_id
from .packing import prepare_short_command
from .state import StateStore, compute_request_digest, find_op_other_targets, generate_op_id, operation_matches_request


def _load_steps_manifest(steps_file: str | None, steps_json: str | None) -> list[dict[str, Any]]:
    raw_text: str | None = None
    if steps_file:
        p = Path(steps_file)
        if not p.is_file():
            raise TLanError("steps_file_missing", f"Steps file not found: {steps_file}", exit_code=EXIT_INVALID)
        try:
            raw_text = p.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise TLanError("steps_file_unreadable", f"Cannot read steps file: {exc}", exit_code=EXIT_INVALID) from exc
    elif steps_json:
        raw_text = steps_json
    else:
        raise TLanError("steps_required", "Provide --steps-file or --steps-json", exit_code=EXIT_INVALID)

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise TLanError("steps_malformed", f"Steps manifest is not valid JSON: {exc}", exit_code=EXIT_INVALID) from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
        steps = parsed["steps"]
    elif isinstance(parsed, list):
        steps = parsed
    else:
        raise TLanError("steps_malformed", "Steps manifest must be a JSON list of step objects (or {steps: [...]})", exit_code=EXIT_INVALID)
    if not steps:
        raise TLanError("steps_empty", "Steps manifest cannot be empty", exit_code=EXIT_INVALID)
    return steps


def _require_str_list(entry: dict[str, Any], key: str, step_id: str) -> list[str]:
    if key not in entry or entry[key] is None:
        return []
    val = entry[key]
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise TLanError(
            "steps_malformed",
            f"Step {step_id!r} {key} must be a list of non-empty strings",
            exit_code=EXIT_INVALID,
        )
    return list(val)


def _require_optional_str(entry: dict[str, Any], key: str, step_id: str) -> str | None:
    if key not in entry or entry[key] is None:
        return None
    val = entry[key]
    if not isinstance(val, str):
        raise TLanError(
            "steps_malformed",
            f"Step {step_id!r} {key} must be a string",
            exit_code=EXIT_INVALID,
        )
    return val


def _validate_and_order_steps(raw_steps: list[dict[str, Any]], target: str, default_timeout: int) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []

    for idx, entry in enumerate(raw_steps):
        if not isinstance(entry, dict):
            raise TLanError("steps_malformed", f"Step at index {idx} must be an object", exit_code=EXIT_INVALID)
        raw_id = entry.get("id")
        if raw_id is not None and not isinstance(raw_id, str):
            raise TLanError("invalid_step_id", f"Step at index {idx} id must be a string", exit_code=EXIT_INVALID)
        sid = validate_step_id(raw_id if raw_id else f"step-{idx + 1}")
        if sid in by_id:
            raise TLanError("duplicate_step_id", f"Duplicate step id {sid!r}", exit_code=EXIT_INVALID)

        deps_raw = entry.get("depends_on")
        if deps_raw is None:
            deps = []
        elif not isinstance(deps_raw, list) or not all(isinstance(d, str) for d in deps_raw):
            raise TLanError("invalid_step_dependency", f"Step {sid!r} depends_on must be a list of step ids", exit_code=EXIT_INVALID)
        else:
            deps = [validate_step_id(d) for d in deps_raw]

        dialect_raw = entry.get("dialect")
        if dialect_raw is not None and not isinstance(dialect_raw, str):
            raise TLanError("invalid_dialect", f"Step {sid!r} dialect must be a string", exit_code=EXIT_INVALID)
        dialect = dialect_raw or "powershell"

        timeout_raw = entry.get("timeout_seconds", entry.get("timeout", default_timeout))
        if isinstance(timeout_raw, bool):
            raise TLanError("packed_operation_refused", f"Step {sid!r} timeout must be int <= 600", exit_code=EXIT_INVALID)
        try:
            timeout_s = int(timeout_raw)
        except (TypeError, ValueError) as exc:
            raise TLanError("invalid_timeout", f"Step {sid!r} invalid timeout: {exc}", exit_code=EXIT_INVALID) from exc

        cmd_val = _require_optional_str(entry, "command", sid)
        cwd_val = _require_optional_str(entry, "cwd", sid)
        expected_cwd_val = _require_optional_str(entry, "expected_cwd", sid)
        return_files = _require_str_list(entry, "return_files", sid)
        claims = _require_str_list(entry, "claims", sid)

        argv_raw = entry.get("argv")
        argv_json = json.dumps(argv_raw) if argv_raw is not None else None
        prepared = prepare_short_command(
            command=cmd_val,
            argv_json=argv_json,
            dialect=dialect,
            timeout_seconds=timeout_s,
            target=target,
        )
        by_id[sid] = {
            "id": sid,
            "depends_on": deps,
            "command": cmd_val,
            "argv_json": argv_json,
            "dialect": prepared["dialect"],
            "transport_command": prepared["transport_command"],
            "cwd": cwd_val,
            "expected_cwd": expected_cwd_val,
            "timeout": timeout_s,
            "return_files": return_files,
            "claims": claims,
        }
        ordered_ids.append(sid)

    for sid in ordered_ids:
        for dep in by_id[sid]["depends_on"]:
            if dep not in by_id:
                raise TLanError("missing_step_dependency", f"Step {sid!r} depends on unknown step {dep!r}", exit_code=EXIT_INVALID)
            if dep == sid:
                raise TLanError("cyclic_step_dependency", f"Step {sid!r} cannot depend on itself", exit_code=EXIT_INVALID)

    # Topological Kahn preserving original declaration order cleanly.
    done: set[str] = set()
    ordered: list[dict[str, Any]] = []
    remaining = list(ordered_ids)
    while remaining:
        progressed = False
        for sid in list(remaining):
            if all(dep in done for dep in by_id[sid]["depends_on"]):
                ordered.append(by_id[sid])
                done.add(sid)
                remaining.remove(sid)
                progressed = True
        if not progressed:
            raise TLanError("cyclic_step_dependency", f"Dependency cycle detected among steps: {', '.join(remaining)}", exit_code=EXIT_INVALID)
    return ordered


def _step_op_id(pipeline_op_id: str, step_id: str) -> str:
    h = hashlib.sha256(f"{pipeline_op_id}:{step_id}".encode("utf-8")).hexdigest()[:12]
    prefix = pipeline_op_id[:36]
    return f"{prefix}-{h}"


def run_pipeline(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    steps_file: str | None = None,
    steps_json: str | None = None,
    op_id: str | None = None,
    plan: bool = False,
) -> tuple[dict[str, Any], int]:
    """Run short ordered caller-owned steps; verify each and stop on failure or unknown."""
    target = cfg["target"]
    clean_op_id = op_id or generate_op_id("pipe")
    raw_steps = _load_steps_manifest(steps_file, steps_json)
    ordered_steps = _validate_and_order_steps(raw_steps, target, int(cfg["job_timeout"]))

    if plan:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "planned": True,
                "command": "pipeline",
                "target": target,
                "op_id": clean_op_id,
                "publication_contents_caller_owned": True,
                "step_count": len(ordered_steps),
                "execution_order": [
                    {
                        "id": s["id"],
                        "depends_on": s["depends_on"],
                        "dialect": s["dialect"],
                        "timeout_seconds": s["timeout"],
                        "transport_command": s["transport_command"],
                        "return_files": s["return_files"],
                        "claims": s["claims"],
                    }
                    for s in ordered_steps
                ],
                "next_actions": [],
            },
            EXIT_OK,
        )

    other = find_op_other_targets(store.root_dir, target, clean_op_id)
    if other:
        raise TLanError(
            "target_mismatch",
            f"--op-id {clean_op_id} is bound to target {other[0]!r}, not {target!r}",
            exit_code=EXIT_INVALID,
        )

    digest_input = {
        "steps": [
            {
                "id": s["id"],
                "depends_on": s["depends_on"],
                "dialect": s["dialect"],
                "transport_command": s["transport_command"],
                "timeout": s["timeout"],
                "cwd": s["cwd"],
                "expected_cwd": s["expected_cwd"],
                "return_files": s["return_files"],
                "claims": s["claims"],
            }
            for s in ordered_steps
        ]
    }
    digest = compute_request_digest("pipeline", target, digest_input)
    existing = store.get_operation(clean_op_id)
    if existing and not operation_matches_request(existing, "pipeline", target, digest_input):
        raise TLanError(
            "op_id_request_mismatch",
            f"--op-id {clean_op_id} is already bound to a different pipeline or target",
            exit_code=EXIT_INVALID,
        )

    step_states: dict[str, dict[str, Any]] = dict((existing or {}).get("steps_state") or {})
    store.upsert_operation(
        clean_op_id,
        {"command": "pipeline", "params": digest_input, "request_digest": digest, "status": "in_progress", "steps_state": step_states},
    )

    step_reports: list[dict[str, Any]] = []
    stopped_at: str | None = None
    stop_reason: str | None = None
    final_exit = EXIT_OK

    for step in ordered_steps:
        sid = step["id"]
        if stopped_at is not None:
            report_entry = {
                "id": sid,
                "status": "skipped_dependency_halted",
                "blocked_by": stopped_at,
                "reason": stop_reason,
                "job_id": None,
                "verified": False,
            }
            step_states[sid] = report_entry
            step_reports.append(report_entry)
            continue

        unmet = [d for d in step["depends_on"] if step_states.get(d, {}).get("status") != "completed"]
        if unmet:
            stopped_at = unmet[0]
            stop_reason = f"dependency {unmet[0]!r} did not complete with verified exit=0"
            report_entry = {
                "id": sid,
                "status": "skipped_dependency_halted",
                "blocked_by": stopped_at,
                "reason": stop_reason,
                "job_id": None,
                "verified": False,
            }
            step_states[sid] = report_entry
            step_reports.append(report_entry)
            final_exit = EXIT_FAILED
            continue

        prev = step_states.get(sid)
        step_op = _step_op_id(clean_op_id, sid)
        try:
            if prev and prev.get("job_id"):
                step_record = store.get_operation(step_op)
                if not step_record or step_record.get("job_id") != prev["job_id"]:
                    raise TLanError("step_evidence_missing", "Original step operation binding is missing or changed; refusing replay", exit_code=EXIT_UNKNOWN, details={"job_id": prev["job_id"]})
            elif prev and prev.get("status") == "completed":
                raise TLanError("step_evidence_missing", "Original step job is missing; refusing replay", exit_code=EXIT_UNKNOWN)
            receipt, rc = run_short_job(
                cfg=cfg,
                store=store,
                params={
                    "command": step["transport_command"],
                    "dialect": step["dialect"],
                    "cwd": step["cwd"],
                    "expected_cwd": step["expected_cwd"],
                    "timeout": step["timeout"],
                    "return_files": step["return_files"],
                    "claims": step["claims"],
                },
                op_id=step_op,
                plan=False,
                command_label="pipeline-step",
            )
        except TLanError as exc:
            err_jid = (exc.details or {}).get("job_id")
            step_status = "unknown" if exc.exit_code == EXIT_UNKNOWN else "failed"
            report_entry = {
                "id": sid,
                "op_id": step_op,
                "job_id": err_jid,
                "status": step_status,
                "exit_code": exc.exit_code,
                "verified": False,
                "error_code": exc.code,
                "error_message": exc.message,
            }
            step_states[sid] = report_entry
            step_reports.append(report_entry)
            stopped_at = sid
            stop_reason = f"{exc.code}: {exc.message}"
            final_exit = exc.exit_code
            continue

        entry_status = "completed" if rc == EXIT_OK else "failed"
        report_entry = {
            "id": sid,
            "op_id": step_op,
            "job_id": receipt["job_id"],
            "status": entry_status,
            "exit_code": rc,
            "worker_exit_code": receipt["result"]["exit_code"],
            "verified": True,
        }
        step_states[sid] = report_entry
        step_reports.append(report_entry)
        if rc != EXIT_OK:
            stopped_at = sid
            stop_reason = f"step {sid!r} verified non-success (exit={receipt['result']['exit_code']})"
            final_exit = rc

    store.upsert_operation(
        clean_op_id,
        {
            "status": "completed" if final_exit == EXIT_OK else ("unknown" if final_exit == EXIT_UNKNOWN else "failed"),
            "exit_code": final_exit,
            "stopped_at_step": stopped_at,
            "steps_state": step_states,
        },
    )

    actions: list[dict[str, Any]] = []
    if final_exit == EXIT_UNKNOWN and stopped_at:
        actions.append(
            {
                "kind": "recover",
                "command": f"t-lan recover --target {target} --op-id {_step_op_id(clean_op_id, stopped_at)} --plan",
                "reason": f"Inspect unknown step {stopped_at!r} original job before resuming pipeline",
                "args": {"target": target, "op_id": _step_op_id(clean_op_id, stopped_at)},
            }
        )

    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": final_exit == EXIT_OK,
            "exit_code": final_exit,
            "command": "pipeline",
            "target": target,
            "op_id": clean_op_id,
            "publication_contents_caller_owned": True,
            "stopped_at_step": stopped_at,
            "stop_reason": stop_reason,
            "steps": step_reports,
            "next_actions": build_next_actions(actions),
        },
        final_exit,
    )
