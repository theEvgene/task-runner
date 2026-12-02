"""Required-check profile validation and digest-bound loading."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


class GateInputError(ValueError):
    """Bad input or unusable profile; fail closed before any GitLab read."""


PROFILE_SCHEMA = "pipeline-observer-checks/1"


def normalize_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    # Strict gate: a profile must declare at least one required check.
    # An empty profile would make ``passed`` vacuous (zero checks green),
    # so it fails closed instead of green-lighting any green parent.
    if profile is None:
        raise GateInputError(
            "required-check profile is required: declare at least one "
            "required job or child pipeline")
    if not isinstance(profile, dict):
        raise GateInputError("required-check profile must be a JSON object")
    if profile.get("schema", PROFILE_SCHEMA) != PROFILE_SCHEMA:
        raise GateInputError(
            f"required-check profile schema must be {PROFILE_SCHEMA}")
    jobs = profile.get("required_jobs", [])
    if (not isinstance(jobs, list)
            or not all(isinstance(j, str) and j.strip() for j in jobs)):
        raise GateInputError("required_jobs must be a list of job names")
    children = _normalize_children(profile.get("child_pipelines", []))
    if "required_child_pipelines" in profile:
        children = _normalize_children(profile["required_child_pipelines"])
    jobs = [j.strip() for j in jobs]
    if not jobs and not children:
        raise GateInputError(
            "required-check profile must declare at least one required "
            "job or child pipeline; an empty profile cannot confirm "
            "a strict passed")
    return {"schema": PROFILE_SCHEMA,
            "source": profile.get("source") or "inline",
            "required_jobs": jobs,
            "child_pipelines": children}


def _normalize_children(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise GateInputError("required_child_pipelines must be a list")
    children: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, str):
            entry = {"name": entry}
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("name"), str)
                or not entry["name"].strip()):
            raise GateInputError(
                "required child entries need a non-empty name")
        cjobs = entry.get("required_jobs", [])
        if (not isinstance(cjobs, list)
                or not all(isinstance(j, str) and j.strip()
                           for j in cjobs)):
            raise GateInputError(
                f"required_jobs for child {entry.get('name')!r} "
                "must be a list of job names")
        children.append({"name": entry["name"].strip(),
                         "required_jobs": [j.strip() for j in cjobs]})
    return children


def load_profile(path: Path, *, expected_digest: str | None = None) -> dict[str, Any]:
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise GateInputError(
            f"cannot read required-check profile {path}: {error}") from error
    if expected_digest is not None and hashlib.sha256(raw).hexdigest() != expected_digest:
        raise GateInputError("required-check profile digest mismatch")
    return parse_profile(raw, path)


def parse_profile(raw: bytes, path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise GateInputError(
            f"required-check profile {path} is not valid JSON: "
            f"{error}") from error
    if isinstance(payload, dict) and "schema" not in payload:
        payload = {**payload, "schema": PROFILE_SCHEMA}
    normalized = normalize_profile(payload)
    normalized["source"] = str(path)
    return normalized
