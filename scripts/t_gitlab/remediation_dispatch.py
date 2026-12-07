"""Use canonical local/bridge command owners for a composite remediation intent."""

from __future__ import annotations

import argparse
from typing import Any

from .bridge_runner import execute_via_bridge
from .bridge_stage import bridge_cfg_from_args
from .models import EXIT_UNKNOWN_MUTATION, TGitlabError
from .remediation import run_remediation
from .remediation_schema import validate_decisions


def dispatch_remediation(params: dict[str, Any], args: argparse.Namespace, store: Any,
                         op_id: str, mode: str, client: Any, override: Any) -> tuple[dict[str, Any], int]:
    # Lazy import avoids the existing cli_exec/cli_resume import cycle.
    from .cli_exec import execute_local, execute_resume
    validate_decisions(params["decisions"], params["url"], params["expected_sha"])

    def call(command: str, options: dict[str, Any], child_id: str, recover: bool):
        child_args = argparse.Namespace(**vars(args))
        child_args.op_id = child_id
        child_args.reconcile_file = child_args.reconcile_b64 = None
        try:
            record = store.get_operation(child_id)
            if recover and record is not None:
                saved = record.get("result") or {}
                if saved.get("error", {}).get("details", {}).get("mutation_attempted") is False:
                    return saved, int(record.get("exit_code") or saved.get("exit_code") or 1)
                result, code, _ = execute_resume(op_id=child_id, args=child_args, store=store,
                                                active_client=client, client_override=override, mode=mode)
                return result, code
            if mode == "bridge" and override is None:
                return execute_via_bridge(command=command, params=options, cfg=bridge_cfg_from_args(args),
                                          store=store, op_id=child_id)
            return execute_local(command, options, client, child_args, store, child_id, mode)
        except TGitlabError as error:
            result = {"command": command, "op_id": child_id, **error.to_dict()}
            no_write = error.details.get("mutation_attempted") is False
            code = error.exit_code if command == "remediation-overview" or no_write else EXIT_UNKNOWN_MUTATION
            record = store.get_operation(child_id)
            if record and error.code != "op_id_request_mismatch":
                store.upsert_operation(child_id, {"status": "blocked" if no_write else "unknown",
                                                  "result": result, "exit_code": code, "error_code": error.code})
            return result, code

    return run_remediation(store, op_id, params, call)
