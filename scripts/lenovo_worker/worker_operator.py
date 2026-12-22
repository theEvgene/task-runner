"""Start/force-stop the configured Lenovo queues; no job result is fabricated."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "scripts" / "lan_bridge"))

import launch
import proc
import reasons
from operator_config import Refused, absolute, need, normalized, read_json, revision, verify_filesystem_layout
from operator_windows import Windows

SCHEMA = "lenovo-worker-operator/1"


def role_plan(configs):
    """Use the same effective command/binding identity as the legacy launcher."""
    seen_shares = {}
    rows = []
    for name, config in configs.items():
        state, shared = Path(config["stateDir"]), Path(config["sharedDir"])
        cwd = Path(config["workerCwd"])
        specs = proc.role_identities(
            config, worker_dir=Path(config["workerDir"]), queue=Path(config["queueDir"]),
            key_file=Path(config["keyFile"]), shared=shared, trash=Path(config["trashDir"]),
            worker_cwd=cwd)
        cleaner_owner = seen_shares.setdefault(shared, name)
        for role in ("worker", "cleaner"):
            rows.append((name, state, role, specs[role], cwd,
                         cleaner_owner if role == "cleaner" else name))
    return rows


def lock_states(stack, configs):
    # All configured states, in stable order. Stop never waits behind a
    # startup or reclaims an unproven lock. Legacy Launch uses the same lock.
    for state in sorted({Path(c["stateDir"]) for c in configs.values()}, key=str):
        lock = launch._acquire_launch_lock(state, immediate=True)
        stack.callback(launch._release_launch_lock, lock)


def confirm_roles(rows, backend, receipt, head):
    """Re-observe every expected owner under the locks before reporting ready."""
    confirmed = set()
    failed = False
    for (name, state, role, spec, _, owner), result in zip(rows, receipt["roles"], strict=True):
        try:
            status, pid = backend.inspect(state, role, spec, head)
            if owner == name:
                need(status == "running" and pid == result.get("pid"), "role-readiness-unconfirmed")
                confirmed.add((name, role))
            else:
                need(status != "running", "duplicate-cleaner-recorded")
                need((owner, role) in confirmed, "shared-cleaner-unconfirmed")
        except (Refused, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            result.update(state="refused", reason=public_reason(error))
            failed = True
    need(not failed, "role-readiness-unconfirmed")


def start(configs, marker, checkout, backend, receipt):
    observed = revision(checkout, marker)
    receipt["revision"] = observed
    rows = role_plan(configs)
    # All queues are preflighted before any role is started.
    for name, config in configs.items():
        state, trash, cwd, specs = launch.prepare(config)
        expected = [r for r in rows if r[0] == name]
        need(all((state, cwd, specs[r[2]]) == (r[1], r[4], r[3]) for r in expected),
             "launch-plan-mismatch")
    verify_filesystem_layout(configs)
    with ExitStack() as locks:
        lock_states(locks, configs)
        for name, state, role, spec, cwd, owner in rows:
            status, _ = backend.inspect(state, role, spec, observed["head"])
            if owner != name:
                need(status != "running", "duplicate-cleaner-recorded")
        need(revision(checkout, marker) == observed, "checkout-changed")
        for name, state, role, spec, cwd, owner in rows:
            if owner != name:
                receipt["roles"].append({"queue": name, "role": role, "state": "shared", "ownerQueue": owner})
                continue
            if role == "cleaner":
                Path(configs[name]["trashDir"]).mkdir(parents=True, exist_ok=True)
            try:
                result = backend.start(state, role, spec, cwd, observed["head"])
            except (Refused, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                receipt["roles"].append({"queue": name, "role": role, "state": "refused",
                                         "reason": public_reason(error)})
                raise
            receipt["roles"].append({"queue": name, "role": role, **result})
        need(revision(checkout, marker) == observed, "checkout-changed")
        confirm_roles(rows, backend, receipt, observed["head"])
    receipt["outcome"] = "ready"


def owned_unknown(config):
    """Read only retained claim IDs and the canonical signed queue verdict."""
    import wait as signed_wait

    queue = Path(config["queueDir"])
    bridge = launch._load_bridge()
    key = bridge.load_key(config["keyFile"], config["keyFormat"], str(queue))
    need((queue / "jobs").is_dir() and (queue / "results").is_dir(), "queue-unavailable")
    claim_dir = queue / "claims"
    try:
        paths = sorted(claim_dir.iterdir())
    except FileNotFoundError:
        paths = []
    unknown, refused = [], []
    for path in paths:
        if not re.fullmatch(r"[0-9a-f]{32}\.json", path.name):
            continue
        job_id = path.stem
        result = signed_wait.job_status(str(queue), key, job_id)
        if result["outcome"] == "waiting":
            unknown.append(job_id)
        elif result["outcome"] != "finished":
            refused.append(job_id)
    return {"state": "observed", "ownedUnknown": unknown, "unverifiedClaims": refused}


def _redact(text, secrets=()):
    value = str(text or "")
    for secret in secrets:
        if secret:
            value = value.replace(secret, "<redacted-secret>")
    return " ".join(reasons.sanitize(value).split())[:300]


def _config_secrets(configs):
    values = []
    for config in configs.values():
        smb = config.get("smb")
        if not isinstance(smb, dict):
            continue
        expected = smb.get("fixtureRequirePassword")
        if expected:
            values.append(str(expected))
        password_file = smb.get("passwordFile")
        if password_file:
            try:
                text = Path(str(password_file)).read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                continue
            lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
            if lines:
                values.append(lines[0])
    return tuple(dict.fromkeys(value for value in values if value))


def public_reason(error):
    if isinstance(error, Refused):
        return str(error)
    if isinstance(error, reasons.Refusal):
        return reasons.describe(error)["reason"]
    if isinstance(error, subprocess.TimeoutExpired):
        return "operation-timeout"
    if isinstance(error, PermissionError):
        return "access-denied"
    if isinstance(error, FileNotFoundError):
        return "path-unavailable"
    if isinstance(error, OSError):
        return "filesystem-unavailable"
    if isinstance(error, (ValueError, KeyError, TypeError)):
        return "input-invalid"
    if isinstance(error, RuntimeError):
        return "operation-failed"
    return "operation-unavailable"


def public_detail(error, secrets=()):
    if isinstance(error, reasons.Refusal):
        return _redact(reasons.describe(error)["detail"], secrets)
    if isinstance(error, Refused):
        return _redact(str(error), secrets)
    if isinstance(error, subprocess.TimeoutExpired):
        timeout = getattr(error, "timeout", None)
        text = f"operation timed out after {timeout}s" if timeout else "operation timed out"
        return _redact(text, secrets)
    return _redact(str(error), secrets) or type(error).__name__


def describe_error(error, secrets=()):
    if isinstance(error, reasons.Refusal):
        report = reasons.describe(error)
        return {"reason": report["reason"],
                "detail": _redact(report["detail"], secrets),
                "nextAction": report["nextAction"],
                "evidence": report["evidence"]}
    if isinstance(error, Refused):
        reason = str(error)
        return {"reason": reason, "detail": _redact(reason, secrets),
                "nextAction": None, "evidence": []}
    return {"reason": public_reason(error),
            "detail": public_detail(error, secrets),
            "nextAction": None, "evidence": []}


def stop(configs, backend, receipt):
    rows = role_plan(configs)
    failed = False
    # No share connect, rollout check, key read, or confirmation before stop.
    # An inaccessible queue must not prevent stopping a locally verified tree.
    with ExitStack() as locks:
        unavailable = {}
        for state in sorted({row[1] for row in rows}, key=str):
            try:
                lock = launch._acquire_launch_lock(state, immediate=True)
                locks.callback(launch._release_launch_lock, lock)
            except (reasons.Refusal, OSError, ValueError, RuntimeError) as error:
                unavailable[state] = public_reason(error)
        for name, state, role, spec, _, _ in rows:
            try:
                need(state not in unavailable, unavailable.get(state, "launch-busy"))
                result = backend.stop(state, role, spec)
                if result["state"] == "partial":
                    failed = True
            except (Refused, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                failed = True
                result = {"state": "refused", "reason": public_reason(error), "killedPids": []}
            receipt["roles"].append({"queue": name, "role": role, **result})
        for name, config in configs.items():
            try:
                evidence = owned_unknown(config)
                if evidence["unverifiedClaims"]:
                    failed = True
            except Exception:
                # Readback may be unavailable after a successful process stop;
                # it is never evidence that no interrupted jobs remain.
                failed = True
                evidence = {"state": "unknown", "ownedUnknown": None, "unverifiedClaims": None}
            receipt["queues"].append({"queue": name, **evidence})
    receipt["outcome"] = "partial" if failed else "stopped"


def execute(intent, path, *, checkout=ROOT, backend=None):
    receipt = {"schema": SCHEMA, "intent": intent, "outcome": "refused",
               "revision": None, "roles": [], "queues": [], "reason": None,
               "detail": None, "nextAction": None, "evidence": [],
               "jobOutcome": "not-evaluated"}
    configs = {}
    try:
        checkout = checkout.resolve(strict=True)
        path = absolute(str(path), local=True)
        need(not path.is_relative_to(checkout), "config-inside-checkout")
        configs, marker = normalized(read_json(path), checkout)
        for c in configs.values():
            need(not path.is_relative_to(Path(c["sharedDir"]))
                 and not path.is_relative_to(Path(c["queueDir"])), "config-inside-share")
        backend = Windows() if backend is None else backend
        if intent == "start":
            start(configs, marker, checkout, backend, receipt)
        elif intent == "stop":
            stop(configs, backend, receipt)
        else:
            raise Refused("intent-invalid")
    except Exception as error:
        report = describe_error(error, _config_secrets(configs))
        receipt["reason"] = report["reason"]
        receipt["detail"] = report["detail"]
        receipt["nextAction"] = report["nextAction"]
        receipt["evidence"] = report["evidence"]
        if receipt["roles"]:
            receipt["outcome"] = "partial"
    return receipt, (0 if receipt["outcome"] in ("ready", "stopped") else 2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("intent", choices=("start", "stop"))
    parser.add_argument("--config", required=True, help="absolute local worker JSON, outside checkout/share")
    args = parser.parse_args(argv)
    receipt, code = execute(args.intent, args.config)
    if receipt["revision"]:
        print("Revision: " + receipt["revision"]["head"][:12], file=sys.stderr)
    if receipt["reason"]:
        detail = f': {receipt["detail"]}' if receipt["detail"] else ""
        print(f'Reason: {receipt["reason"]}{detail}', file=sys.stderr)
    for row in receipt["roles"]:
        print(f'{row["queue"]} {row["role"]}: {row["state"]}', file=sys.stderr)
    print(json.dumps(receipt, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
