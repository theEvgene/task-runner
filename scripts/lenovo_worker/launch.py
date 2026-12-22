"""One Windows shortcut entry for the Lenovo side (stdlib only).

After one-time local setup, a single run: connects the existing SMB share
with credentials from a local file (never in args/log/output), verifies the
existing queue/key/share, then starts the worker (sibling ``worker.py``)
and the cleaner (sibling ``cleaner.py``) as detached processes.

Refuses without side effects when: the launcher cwd (or a configured
``workerCwd``) is a UNC path, a mapped network drive, cannot be proven
local, or is not an existing local directory, config/password missing, SMB
unreachable or credentials wrong, the configured ``sharedDir`` is not the
mapped share directory, queue or
key unusable, the worker delivery is missing, trash/state misplaced, a pid
file is corrupt/foreign/unprovable or a live pid runs under a changed
command/binding, another launch holds the lock, or a second launch races.
The SMB ``unc`` value is the only allowed UNC path: it names the share, never
a working directory to run in.

Every refusal carries one reason code and one bounded next action; the receipt
reports the worker/cleaner launch only (``scope``/``jobOutcome``) and never
claims that any job ran or completed. Printed text is redacted, so no
credential, host name, or private absolute path leaves the launcher.
A provably dead pid (including a legacy record or a changed config under a
dead pid) is a safe reboot recovery: under the held launch lock the stale
file is removed and the role is started fresh. Both roles are inspected
before either is spawned, so an ambiguous role anywhere starts nothing and
deletes nothing. Never creates the queue,
never writes jobs or results, never kills or replaces a running process, never
prints secrets.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

LAUNCH_SCHEMA = "lenovo-launch/1"
HERE = Path(__file__).resolve().parent

sys.path.insert(0, str(HERE))
import proc  # noqa: E402  (sibling helper, same delivery)
import reasons  # noqa: E402  (single owner of refusal reasons)
import share_probe  # noqa: E402  (bounded SMB probe, observations only)
from launch_lock import acquire as _acquire_launch_lock, release as _release_launch_lock  # noqa: E402


def _load_bridge():
    path = HERE.parent / "lan_bridge" / "lan_bridge.py"
    if not path.is_file():
        override = os.environ.get("DELL_LAN_BRIDGE_DIR")
        if override:
            path = Path(override) / "lan_bridge.py"
    if not path.is_file():
        raise reasons.Refusal("client-missing",
                              "bridge client not found (scripts/lan_bridge/lan_bridge.py)")
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("lenovo_launch_bridge", str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules["lenovo_launch_bridge"] = module
    spec.loader.exec_module(module)
    return module


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _abs(value: str, name: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise reasons.Refusal("config-invalid", f"{name} must be an absolute path")
    return path


def _load_config(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as error:
        raise reasons.Refusal("config-unreadable") from error
    if not isinstance(data, dict):
        raise reasons.Refusal("config-invalid", "config must be a JSON object")
    return data


def _norm(path: Path | str) -> str:
    """Lexical absolute form for layout checks (no existence required)."""

    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _within_or_equal(child: Path | str, parent: Path | str) -> bool:
    child_n, parent_n = _norm(child), _norm(parent)
    return child_n == parent_n or child_n.startswith(parent_n + os.sep)


def _redact(text: object, secrets: tuple[str, ...], limit: int = 200) -> str:
    value = str(text or "")
    for secret in secrets:
        if secret:
            value = value.replace(secret, "<redacted-secret>")
    value = reasons.sanitize(value)
    return " ".join(value.split())[:limit]


def _secret_values(smb: object) -> tuple[str, ...]:
    values: list[str] = []
    if not isinstance(smb, dict):
        return ()
    expected = smb.get("fixtureRequirePassword")
    if expected:
        values.append(str(expected))
    password_file = smb.get("passwordFile")
    if password_file:
        try:
            text = Path(str(password_file)).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            text = ""
        lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
        if lines:
            values.append(lines[0])
    return tuple(dict.fromkeys(value for value in values if value))


def _sanitize_observation(value: object, secrets: tuple[str, ...]) -> object:
    if isinstance(value, dict):
        return {str(key): _sanitize_observation(item, secrets)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_observation(item, secrets) for item in value]
    if isinstance(value, str):
        return _redact(value, secrets)
    return value


def _connect_share(smb: object) -> dict:
    """Run the bounded probe; preserve concrete safe failures, never leak secrets."""
    secrets = _secret_values(smb)
    try:
        result = share_probe.connect_share(smb)
    except reasons.Refusal as error:
        raise reasons.Refusal(
            error.reason,
            _redact(error.detail, secrets),
            _sanitize_observation(error.observations, secrets)) from error
    except subprocess.TimeoutExpired as error:
        timeout = getattr(error, "timeout", None)
        detail = "share probe timed out" + (f" after {timeout}s" if timeout else "")
        raise reasons.Refusal("smb-share-unconfirmed", detail,
                              {"shareStatus": "MAP-FAILED", "shareVisible": False}) from error
    except OSError as error:
        detail = _redact(f"share probe failed: {error}", secrets)
        raise reasons.Refusal("smb-share-unconfirmed", detail,
                              {"shareStatus": "MAP-FAILED", "shareVisible": False}) from error
    except Exception as error:
        detail = _redact(f"share probe failed: {type(error).__name__}: {error}", secrets)
        raise reasons.Refusal("smb-share-unconfirmed", detail,
                              {"shareStatus": "MAP-FAILED", "shareVisible": False}) from error
    if not isinstance(result, dict):
        raise reasons.Refusal("smb-share-unconfirmed",
                              "share probe returned invalid observations")
    return _sanitize_observation(result, secrets)


def _diagnostic_text(observations: dict) -> str:
    diag = observations.get("shareDiagnostic")
    parts: list[str] = []
    if isinstance(diag, dict):
        for key in ("stage", "errorType", "win32Code", "exitCode"):
            value = diag.get(key)
            if value is not None and value != "":
                parts.append(f"{key}={value}")
        detail = diag.get("detail")
        if detail:
            parts.append(f"detail={detail}")
    elif observations.get("shareDetail"):
        parts.append(str(observations["shareDetail"]))
    return " ".join(parts)[:240]


def _with_diagnostic(verdict: reasons.Refusal | None,
                     observations: dict) -> reasons.Refusal | None:
    if verdict is None:
        return None
    diagnostic = _diagnostic_text(observations)
    if not diagnostic:
        return verdict
    base = verdict.detail or reasons.REASONS[verdict.reason]["detail"]
    detail = base if diagnostic in base else f"{base}: {diagnostic}"
    return reasons.Refusal(verdict.reason, detail[:300], verdict.observations)


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _check_layout(queue: Path, shared: Path, trash: Path, state: Path) -> None:
    """Refuse overlapping placements BEFORE any directory is created.

    ``trash``/``state`` must live outside the queue and the shared folder,
    so ``mkdir(parents=True)`` can never materialize queue parents and the
    cleaner can never treat state as a cleaning target.
    """

    if queue == shared:
        raise reasons.Refusal("layout-overlap", "queueDir and sharedDir must differ")
    for label, first, second, second_label in (
            ("trashDir", trash, queue, "queueDir"),
            ("trashDir", trash, shared, "sharedDir"),
            ("stateDir", state, queue, "queueDir"),
            ("stateDir", state, shared, "sharedDir"),
            ("trashDir", trash, state, "stateDir")):
        if _within_or_equal(first, second):
            raise reasons.Refusal("layout-overlap",
                                  f"{label} must be outside {second_label}")


def _inspect_role(state_dir: Path, role: str, command: list[str],
                  marker: str, binding: dict,
                  binding_subset: dict | None = None) -> tuple[str, int | None]:
    """Classify a role WITHOUT spawning: ("running", pid) or ("absent", None).

    Delegates to the shared ``proc.inspect_role``: a dead pid is a safe
    reboot recovery, while anything that could still be live (corrupt,
    foreign or unprovable command line, changed config/binding, incomplete
    start) refuses as ``role-ambiguous``. Callers inspect both roles before
    spawning either and delete nothing when any role is ambiguous.
    """

    result = proc.inspect_role(state_dir, role, marker=marker,
                               command=command, binding=binding,
                               binding_subset=binding_subset)
    if result["state"] == "running":
        return ("running", result["pid"])
    if result["state"] in ("absent", "stale"):
        return ("absent", None)
    raise reasons.Refusal("role-ambiguous", result["detail"])


def _ensure_role(state_dir: Path, role: str, command: list[str],
                 marker: str, binding: dict, cwd: Path | None = None,
                 binding_subset: dict | None = None) -> dict:
    """Start the role once, or report the running owner. Never kill/replace."""

    command = [str(p) for p in command]
    state, pid = _inspect_role(state_dir, role, command, marker, binding,
                               binding_subset)
    if state == "running":
        return {"role": role, "state": "already-running", "pid": pid}
    pid_file = state_dir / f"{role}.pid"
    if pid_file.exists():
        # Stale reboot record classified absent above: remove under the held
        # launch lock so the exclusive create below cannot hit a leftover.
        try:
            pid_file.unlink()
        except OSError as error:
            raise reasons.Refusal("role-ambiguous",
                                  f"ambiguous {role} state (stale pid file cannot be "
                                  f"removed); verify, then remove {role}.pid in "
                                  f"stateDir") from error
    log_file = state_dir / f"{role}.log"
    # Persist uncertainty before spawn so a failed pid write cannot permit
    # a second launcher to silently start a duplicate.
    starting_file = state_dir / f"{role}.starting"
    with starting_file.open("x", encoding="utf-8"):
        pass
    try:
        new_pid = proc.spawn_detached(command, log_file, cwd)
    except OSError as error:
        raise reasons.Refusal("role-ambiguous",
                              f"ambiguous {role} state (start failed); verify the role "
                              f"before removing {role}.starting in stateDir") from error
    try:
        proc.write_pid_file(pid_file, new_pid, marker, _now(),
                            {"command": command, "binding": binding})
    except FileExistsError as error:
        raise reasons.Refusal("role-ambiguous",
                              f"ambiguous {role} state (pid file appeared mid-start); "
                              "verify the started process before recovery") from error
    except OSError as error:
        raise reasons.Refusal("role-ambiguous",
                              f"ambiguous {role} state (pid write failed after start); "
                              f"verify started pid {new_pid} before recovery") from error
    try:
        starting_file.unlink()
    except OSError as error:
        raise reasons.Refusal("role-ambiguous",
                              f"ambiguous {role} state (start marker remains); verify "
                              f"pid {new_pid} before removing {role}.starting in stateDir") from error
    if not proc.is_alive(new_pid):
        raise reasons.Refusal("role-start-failed",
                              f"{role} exited at once; read {role}.log in stateDir")
    return {"role": role, "state": "started", "pid": new_pid}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="launch.py", description="Lenovo one-shortcut launcher")
    parser.add_argument("--config", required=True, help="absolute path of the local JSON config")
    return parser


def _launcher_cwd() -> str | None:
    try:
        return os.getcwd()
    except OSError:
        return None


def _refuse(summary: dict, refusal: reasons.Refusal) -> int:
    report = reasons.describe(refusal)
    summary.update({"outcome": "refused", "reason": report["reason"],
                    "observed": report["state"], "detail": report["detail"],
                    "nextAction": report["nextAction"], "evidence": report["evidence"]})
    print(f"launch refused: {report['detail']}", file=sys.stderr)
    print(json.dumps(summary, ensure_ascii=False))
    return 2


def prepare(config: dict) -> tuple:
    """Shared launch preflight; no state directories or processes are created."""
    if any(name not in config for name in ("queueDir", "sharedDir", "keyFile")):
        raise reasons.Refusal("config-invalid", "config field is missing")
    queue = _abs(str(config["queueDir"]), "queueDir")
    shared = _abs(str(config["sharedDir"]), "sharedDir")
    key_file = _abs(str(config["keyFile"]), "keyFile")
    trash = _abs(str(config.get("trashDir", "") or ""), "trashDir")
    state = _abs(str(config.get("stateDir", "") or ""), "stateDir")
    # A remote/unprovable cwd refuses before any layout, SMB, lock, or spawn
    # work: the SMB ``unc`` names a share, never a working directory. A
    # local absolute path must also exist as a directory, or the spawn
    # would escape as an unclassified OSError.
    worker_cwd: Path | None = None
    launcher_cwd = _launcher_cwd()
    observations = {"cwd": reasons.cwd_safety(launcher_cwd)}
    if observations["cwd"] == "local":
        observations["cwdPresent"] = Path(str(launcher_cwd)).is_dir()
    if config.get("workerCwd"):
        raw_cwd = str(config["workerCwd"])
        observations["workerCwd"] = reasons.cwd_safety(raw_cwd)
        if observations["workerCwd"] == "local":
            observations["workerCwdPresent"] = Path(raw_cwd).is_dir()
        worker_cwd = Path(raw_cwd)
    verdict = reasons.classify_cwd(observations)
    if verdict is not None:
        raise verdict
    _check_layout(queue, shared, trash, state)
    observations.update(_connect_share(config.get("smb") or {}))
    # Two separate facts: the probe's own visibility token and the
    # configured sharedDir. Overwriting one with the other would label a
    # wrong sharedDir as a contradiction and state something untrue.
    observations["sharePathPresent"] = _safe_is_dir(shared)
    observations["queuePresent"] = (
        _safe_is_dir(queue) and _safe_is_dir(queue / "jobs")
        and _safe_is_dir(queue / "results"))
    worker_dir = Path(str(config.get("workerDir") or str(HERE)))
    specs = proc.role_identities(
        config, worker_dir=worker_dir, queue=queue, key_file=key_file,
        shared=shared, trash=trash, key_format=str(config.get("keyFormat", "raw")),
        worker_cwd=worker_cwd)
    if not config.get("workerCommand") and not config.get("cleanerCommand"):
        observations["workerPresent"] = (
            _safe_is_file(worker_dir / "worker.py")
            and _safe_is_file(_default_cleaner(worker_dir)))
    # Evidence-backed only: an unsupported or contradictory observation
    # refuses as unknown instead of concluding a cause.
    verdict = _with_diagnostic(reasons.classify(observations), observations)
    if verdict is not None:
        raise verdict
    try:
        bridge = _load_bridge()
    except reasons.Refusal:
        raise
    except Exception as error:
        raise reasons.Refusal(
            "client-missing",
            _redact(f"bridge client unavailable: {error}",
                    _secret_values(config.get("smb")))) from error
    try:
        bridge.load_key(str(key_file), str(config.get("keyFormat", "raw")), str(queue))
    except Exception as error:
        raise reasons.Refusal("key-unusable", f"key unusable: {error}") from error
    try:
        key_resolved = key_file.resolve()
        for label, root in (("queue", queue), ("shared LAN folder", shared),
                            ("checkout", HERE.parent.parent)):
            try:
                inside = key_resolved.relative_to(root.resolve()) is not None
            except ValueError:
                inside = False
            if inside:
                raise reasons.Refusal("key-misplaced", f"key inside the {label}")
    except reasons.Refusal:
        raise
    except OSError as error:
        raise reasons.Refusal("key-unusable", "key custody unprovable") from error
    return state, trash, worker_cwd, specs


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    summary: dict = {"schema": LAUNCH_SCHEMA, "scope": "worker-launch",
                     "jobOutcome": "not-evaluated", "at": _now(), "roles": []}
    config: dict = {}
    try:
        config = _load_config(Path(args.config))
        state, trash, worker_cwd, specs = prepare(config)
        lock = _acquire_launch_lock(state)
        try:
            trash.mkdir(parents=True, exist_ok=True)
            # Inspect BOTH roles before spawning either: an ambiguous role
            # anywhere refuses with nothing started or duplicated.
            planned = tuple((role, specs[role])
                            for role in ("worker", "cleaner"))
            for role, spec in planned:
                _inspect_role(state, role, spec["command"], spec["marker"],
                              spec["binding"], spec.get("binding_subset"))
            for role, spec in planned:
                try:
                    summary["roles"].append(
                        _ensure_role(state, role, spec["command"],
                                     spec["marker"], spec["binding"],
                                     worker_cwd, spec.get("binding_subset")))
                except OSError as error:
                    raise reasons.Refusal("role-start-failed", "role start failed") from error
        finally:
            _release_launch_lock(lock)
        summary.update({"outcome": "ready", "reason": "none", "nextAction": "none"})
    except reasons.Refusal as error:
        return _refuse(summary, error)
    except (ValueError, KeyError, RuntimeError, OSError,
            subprocess.SubprocessError) as error:
        # Residual environment failure (for example a spawn cwd that vanished
        # after the preflight): still one sanitized receipt, never a traceback.
        secrets = _secret_values(config.get("smb")) if isinstance(config, dict) else ()
        return _refuse(summary, reasons.Refusal(reasons.UNKNOWN,
                                                _redact(str(error), secrets)))
    print(json.dumps(summary, ensure_ascii=False))
    states = ", ".join(f'{r["role"]}:{r["state"]}:{r["pid"]}' for r in summary["roles"])
    print(f"launch ready ({states})", file=sys.stderr)
    return 0


def _default_cleaner(worker_dir: Path) -> Path:
    return worker_dir / "cleaner.py"


if __name__ == "__main__":
    raise SystemExit(main())
