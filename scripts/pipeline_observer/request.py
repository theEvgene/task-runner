#!/usr/bin/env python3
"""Dell side: build the signed-queue job for the Lenovo pipeline probe.

Writes two files plus one staged profile copy, and nothing else:

- a request file (schema ``pipeline-observer-request/1``) naming the
  canonical MR URL, the expected source SHA, the required-check profile
  digest, and the exact profile bytes the probe must read;
- a staged copy of the Dell-local profile file (content-addressed
  ``pipeline-profile-<sha16>.json``) in the stage dir;
- a command file holding exactly one Lenovo command: one invocation of
  ``probe.py`` pinned under the installed skill dir
  (``<lenovo-skill-dir>/scripts/pipeline_observer/probe.py``) with the
  profile path, its SHA-256, the MR URL, and the expected SHA.

The caller submits the command file with the existing signed bridge
client and reads the result back with ``readback.py``. This writer
performs no network access, never touches the queue, and never handles
the queue key.

Fail-closed: the MR URL must parse, the SHA must be 40 lowercase hex,
the profile must be a non-empty ``pipeline-observer-checks/1`` document,
and the Lenovo interpreter, skill dir, and checkout must be absolute
paths. Command parts are PowerShell single-quoted (embedded
apostrophes doubled), so `$`, backticks, and double quotes stay
literal; line breaks are refused. The retired ``--lenovo-flow-dir``
and ``--lenovo-client-dir`` flags fail closed: live reads use the
t-gitlab transport on Lenovo, and the probe driver is pinned through
``--lenovo-skill-dir``, never selected by a caller-supplied dir.
Read-only: this route never authorizes a push or an
MR write.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    from gate import GateInputError, canonical_url, load_profile
    from probe import SHA_RE
except ImportError:  # package-style invocation from the repo root
    from pipeline_observer.gate import (  # type: ignore[no-redef]
        GateInputError, canonical_url, load_profile)
    from pipeline_observer.probe import SHA_RE  # type: ignore[no-redef]

SCHEMA = "pipeline-observer-request/1"
PROFILE_PREFIX = "pipeline-profile-"


def _absolute(value: str, label: str) -> str:
    if not value or not Path(value).is_absolute():
        raise GateInputError(f"{label} must be an absolute path")
    return value


def _shell_safe(value: str, label: str) -> str:
    # The command file holds exactly one line executed through
    # PowerShell on the worker side. Parts are single-quoted below
    # (apostrophes doubled), which keeps every character literal except
    # a line break, so only line breaks are refused here fail-closed.
    if "\n" in value or "\r" in value:
        raise GateInputError(f"{label} must not contain line breaks")
    return value


def _ps_quote(part: str) -> str:
    # PowerShell single-quoted string: fully literal, no $ or backtick
    # expansion; an embedded apostrophe is written doubled.
    return "'" + part.replace("'", "''") + "'"


def profile_digest_and_name(raw: bytes) -> tuple[str, str]:
    digest = hashlib.sha256(raw).hexdigest()
    return digest, f"{PROFILE_PREFIX}{digest[:16]}.json"


def stage_profile(profile_file: str, stage_dir: Path) -> tuple[str, int, str]:
    """Validate the Dell-local profile and stage its exact bytes.

    Returns ``(staged name, byte length, sha256)``. The staged copy is
    content-addressed: an existing same-named file with different bytes
    refuses instead of being replaced.
    """

    source = Path(profile_file)
    try:
        raw = source.read_bytes()
    except OSError as error:
        raise GateInputError(f"--profile-file is unreadable: {error}")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GateInputError(f"--profile-file is not valid UTF-8: {error}")
    try:
        load_profile(source)
    except GateInputError as error:
        raise GateInputError(f"--profile-file is not usable: {error}")
    digest, name = profile_digest_and_name(raw)
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_dir / name
    if staged.is_file():
        try:
            if staged.read_bytes() != raw:
                raise GateInputError(
                    f"staged profile {name} already exists with different bytes; "
                    "remove it before staging")
        except OSError as error:
            raise GateInputError(f"staged profile is unreadable: {error}")
    else:
        try:
            staged.write_bytes(raw)
        except OSError as error:
            raise GateInputError(f"cannot stage profile to {staged}: {error}")
    return name, len(raw), digest


def build_command(python: str, skill_dir: str, mr_url: str,
                  profile_lenovo: str, profile_sha: str, sha: str) -> str:
    # Leading `&` is the PowerShell call operator: without it a line
    # starting with a quoted path is a syntax error instead of an
    # invocation. The line is executed with `powershell -Command`.
    script = str(Path(skill_dir) / "scripts" / "pipeline_observer" / "probe.py")
    parts = [python, script, "--url", mr_url, "--profile",
             profile_lenovo, "--profile-sha256", profile_sha,
             "--expected-sha", sha]
    return "& " + " ".join(_ps_quote(part) for part in parts)


def build_request(mr_url: str, expected_sha: str, profile_file: str,
                  profile_lenovo: str, python: str, skill_dir: str,
                  checkout: str, stage_dir: str | Path | None = None,
                  timeout_seconds: int = 300,
                  max_output_bytes: int = 65536) -> tuple[dict, str]:
    want = (expected_sha or "").lower()
    if not SHA_RE.fullmatch(want):
        raise GateInputError("expected-sha must be 40 lowercase hex")
    canonical = canonical_url(mr_url)
    _absolute(python, "--python")
    _absolute(skill_dir, "--lenovo-skill-dir")
    _absolute(checkout, "--lenovo-checkout")
    _shell_safe(python, "--python")
    _shell_safe(skill_dir, "--lenovo-skill-dir")
    _shell_safe(checkout, "--lenovo-checkout")
    if not profile_lenovo:
        raise GateInputError("--profile is required")
    _shell_safe(profile_lenovo, "--profile")
    if not profile_file:
        raise GateInputError("--profile-file is required")
    if not 1 <= timeout_seconds <= 600:
        raise GateInputError("--job-timeout must be within 1..600")
    if not 1 <= max_output_bytes <= 262144:
        raise GateInputError("--job-max-output must be within 1..262144")
    staged_parent = Path(stage_dir) if stage_dir else None
    if staged_parent is None:
        raise GateInputError("--stage-dir is required")
    staged_name, staged_bytes, staged_sha = stage_profile(
        profile_file, staged_parent)
    command = build_command(python, skill_dir, canonical, profile_lenovo,
                            staged_sha, want)
    request = {
        "schema": SCHEMA,
        "mr_url": canonical,
        "expected_sha": want,
        "profile": profile_lenovo,
        "profileFile": str(Path(profile_file)),
        "profileStagedName": staged_name,
        "profileBytes": staged_bytes,
        "profileSha256": staged_sha,
        "lenovo": {"python": python, "skill_dir": skill_dir,
                   "checkout": checkout},
        "job": {"timeout_seconds": timeout_seconds,
                "max_output_bytes": max_output_bytes},
        "command": command,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return request, command


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="request.py", description=__doc__)
    parser.add_argument("--mr-url", required=True)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--profile", required=True,
                        help="profile path as spelled on Lenovo "
                             "(the staged copy must carry the exact bytes)")
    parser.add_argument("--profile-file", required=True,
                        help="Dell-local required-check profile JSON "
                             "(pipeline-observer-checks/1); staged by bytes")
    parser.add_argument("--stage-dir", required=True,
                        help="local dir for the staged profile copy "
                             "(the LAN share the Lenovo path names)")
    parser.add_argument("--python", required=True)
    parser.add_argument("--lenovo-skill-dir", required=True,
                        help="absolute installed skill dir on Lenovo "
                             "(pins scripts/pipeline_observer/probe.py)")
    parser.add_argument("--lenovo-checkout", required=True)
    parser.add_argument("--job-timeout", type=int, default=300)
    parser.add_argument("--job-max-output", type=int, default=65536)
    parser.add_argument("--request-file", type=Path, required=True)
    parser.add_argument("--command-file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        request, command = build_request(
            args.mr_url, args.expected_sha, args.profile_file, args.profile,
            args.python, args.lenovo_skill_dir, args.lenovo_checkout,
            args.stage_dir, args.job_timeout, args.job_max_output)
    except GateInputError as error:
        parser.error(str(error))
    args.request_file.parent.mkdir(parents=True, exist_ok=True)
    args.request_file.write_text(
        json.dumps(request, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    args.command_file.parent.mkdir(parents=True, exist_ok=True)
    args.command_file.write_text(command + "\n", encoding="utf-8")
    digest = hashlib.sha256(
        json.dumps(request, ensure_ascii=False,
                   separators=(",", ":")).encode("utf-8")).hexdigest()
    print(f"request_sha256={digest}")
    print(f"command={command}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
