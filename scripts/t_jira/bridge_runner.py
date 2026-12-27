#!/usr/bin/env python3
"""Transport-only signed LAN runner for the Dell t-jira entry.

Reads one JSON request on stdin, renders the Lenovo argv for the declared
PowerShell transport, publishes one signed job, and prints one JSON result.
Credentials and Jira settings never travel through this process.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
for _dep in (SCRIPTS / "lan_bridge", SCRIPTS / "dell_lan"):
    if str(_dep) not in sys.path:
        sys.path.insert(0, str(_dep))

import lan_bridge as bridge  # noqa: E402
import shell_command as shell_cmd  # noqa: E402

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
JOB_ID = re.compile(r"^[0-9a-f]{32}$")


class RequestError(ValueError):
    """The Dell request is unusable before any signed publish."""


def _text(request: dict, name: str) -> str:
    value = request.get(name)
    if not isinstance(value, str) or not value.strip():
        raise RequestError(f"{name} must be a non-empty string")
    return value


def _absolute(request: dict, name: str) -> str:
    value = _text(request, name)
    if not os.path.isabs(value):
        raise RequestError(f"{name} must be an absolute path")
    return value


def _job_id(request: dict, required: bool) -> str | None:
    value = request.get("job_id")
    if value in (None, ""):
        if required:
            raise RequestError("job_id is required for fetch")
        return None
    if not isinstance(value, str) or not JOB_ID.fullmatch(value):
        raise RequestError("job_id must be exactly 32 lowercase hex")
    return value


def _env_values(request: dict) -> dict[str, str]:
    raw = request.get("env") or {}
    if not isinstance(raw, dict):
        raise RequestError("env must be an object")
    values: dict[str, str] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not ENV_NAME.fullmatch(name):
            raise RequestError("env names must be shell-safe identifiers")
        if not isinstance(value, str) or "\x00" in value:
            raise RequestError(f"env {name} must be a NUL-free string")
        values[name] = value
    return values


def _parts(request: dict, env: dict[str, str]) -> list[tuple[str, str]]:
    raw = request.get("parts")
    if not isinstance(raw, list) or not raw:
        raise RequestError("parts must be a non-empty list")
    parts: list[tuple[str, str]] = []
    for part in raw:
        if isinstance(part, str):
            if not part:
                raise RequestError("parts must not contain empty strings")
            parts.append(("literal", part))
        elif isinstance(part, dict) and set(part) == {"env"}:
            name = part["env"]
            if name not in env:
                raise RequestError("parts reference an undeclared env value")
            parts.append(("env", name))
        else:
            raise RequestError("each part must be a string or {env: NAME}")
    return parts


def render(parts: list[tuple[str, str]], env: dict[str, str]) -> str:
    prefix = ""
    for name, value in env.items():
        encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
        prefix += (
            f"$env:{name}=[Text.Encoding]::UTF8.GetString("
            f"[Convert]::FromBase64String('{encoded}')); "
        )
    pieces = [
        f"$env:{value}" if kind == "env" else
        "'" + value.replace("'", "''") + "'"
        for kind, value in parts
    ]
    program = prefix + "& " + " ".join(pieces)
    if '"' in program:
        raise RequestError(
            "rendered PowerShell program contains a transport-unsafe quote"
        )
    return f'{shell_cmd.POWERSHELL_LAUNCHER} "{program}"'


def _load_key(request: dict) -> bytes:
    queue = _absolute(request, "queue_dir")
    key_file = _absolute(request, "key_file")
    key_format = request.get("key_format") or "raw"
    if key_format not in ("raw", "base64"):
        raise RequestError("key_format must be raw or base64")
    return bridge.load_key(key_file, key_format, queue)


def _wait(request: dict, name: str, default: float) -> float:
    value = request.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RequestError(f"{name} must be a number of seconds")
    if not (0 < value < float("inf")):
        raise RequestError(f"{name} must be positive and finite")
    return float(value)


def _fetch(request: dict, key: bytes, job_id: str) -> dict:
    try:
        # Omit the keyword to preserve the bridge's adaptive default.
        options = {}
        if "poll_seconds" in request:
            options["poll_seconds"] = _wait(request, "poll_seconds", 2.0)
        return bridge.fetch_result(
            _absolute(request, "queue_dir"),
            key,
            job_id,
            timeout_seconds=_wait(request, "wait_seconds", 600.0),
            **options,
        )
    except bridge.FetchTimeout as exc:
        # Keep the original signed id in the timeout envelope so the caller
        # re-reads the same job instead of publishing another one.
        exc.job_id = job_id
        raise


def run(request: dict) -> tuple[dict, int]:
    action = request.get("action")
    if action == "fetch":
        job_id = _job_id(request, required=True)
        key = _load_key(request)
        return {"ok": True, "job_id": job_id, "payload": _fetch(request, key, job_id)}, 0
    if action != "run":
        raise RequestError("action must be run or fetch")

    env = _env_values(request)
    parts = _parts(request, env)
    command = render(parts, env)
    queue = _absolute(request, "queue_dir")
    cwd = _absolute(request, "cwd")
    key = _load_key(request)
    timeout = request.get("timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, int):
        raise RequestError("timeout_seconds must be an integer 1..600")
    max_output = request.get("max_output_bytes", 262144)
    if isinstance(max_output, bool) or not isinstance(max_output, int) or max_output < 1:
        raise RequestError("max_output_bytes must be a positive integer")
    job_id = bridge.submit_job(
        queue,
        key,
        command,
        cwd,
        timeout_seconds=timeout,
        max_output_bytes=max_output,
        dialect="powershell",
        expected_working_directory=cwd,
        job_id=_job_id(request, required=False),
    )
    return {"ok": True, "job_id": job_id, "payload": _fetch(request, key, job_id)}, 0


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    try:
        request = json.load(sys.stdin)
        if not isinstance(request, dict):
            raise RequestError("request must be a JSON object")
        body, code = run(request)
    except bridge.FetchTimeout as exc:
        original = getattr(exc, "job_id", None)
        if not isinstance(original, str) and isinstance(request, dict):
            original = request.get("job_id")
        body = {
            "ok": False,
            "outcome": "timeout",
            "error": {
                "code": "bridge_wait_timeout",
                "message": "bounded wait expired; outcome unknown, re-read the SAME id",
            },
        }
        if isinstance(original, str) and JOB_ID.fullmatch(original):
            body["job_id"] = original
        code = 3
    except bridge.JobExistsError:
        body = {
            "ok": False,
            "error": {
                "code": "job_exists",
                "message": "job id already exists in the signed queue",
            },
        }
        code = 2
    except (RequestError, bridge.BridgeError, bridge.ProtocolError,
            bridge.FileQueueError, ValueError, OSError) as exc:
        message = str(exc).replace("\r", " ").replace("\n", " ")[:300]
        body = {"ok": False, "error": {"code": "bridge_error", "message": message}}
        code = 2
    sys.stdout.write(json.dumps(body, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
