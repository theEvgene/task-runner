"""Transfer-review input byte digest binding and verification helpers."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .models import EXIT_INVALID, TGitlabError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def normalize_input_sha256(value: Any, *, label: str = "--input-sha256") -> str:
    if not isinstance(value, str) or not value.strip():
        raise TGitlabError(
            "transfer_input_digest_invalid",
            f"{label} must be a 64-hex SHA-256 digest",
            exit_code=EXIT_INVALID,
        )
    digest = value.strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        raise TGitlabError(
            "transfer_input_digest_invalid",
            f"{label} must be a 64-hex SHA-256 digest",
            exit_code=EXIT_INVALID,
        )
    return digest


def read_transfer_input_bytes(path: str | Path) -> bytes:
    p = Path(str(path))
    try:
        if not p.is_file():
            raise TGitlabError(
                "transfer_input_unreadable",
                f"Transfer-review input file not found: {p}",
                exit_code=EXIT_INVALID,
            )
        raw = p.read_bytes()
    except TGitlabError:
        raise
    except OSError as exc:
        raise TGitlabError(
            "transfer_input_unreadable",
            f"Cannot read transfer-review input file {p}: {exc}",
            exit_code=EXIT_INVALID,
        ) from exc
    if not raw:
        raise TGitlabError(
            "transfer_input_invalid",
            f"Transfer-review input file is empty: {p}",
            exit_code=EXIT_INVALID,
        )
    return raw


def input_bytes_sha256(path: str | Path) -> str:
    return hashlib.sha256(read_transfer_input_bytes(path)).hexdigest()


def bind_transfer_input(params: dict[str, Any], *, expected_sha256: Any = None) -> dict[str, Any]:
    """Bind the input snapshot bytes to the request, or verify a supplied expected digest."""
    updated = dict(params)
    input_file = updated.get("input_file")
    supplied = expected_sha256 if expected_sha256 is not None else updated.get("input_sha256")
    if not input_file:
        if supplied is not None:
            raise TGitlabError(
                "transfer_input_digest_invalid",
                "--input-sha256 requires a transfer-review input file",
                exit_code=EXIT_INVALID,
            )
        return updated
    actual = input_bytes_sha256(str(input_file))
    if supplied is not None:
        expected = normalize_input_sha256(supplied)
        if actual != expected:
            raise TGitlabError(
                "transfer_input_digest_mismatch",
                f"Transfer-review input bytes changed: expected SHA-256 {expected}, observed {actual}",
                exit_code=EXIT_INVALID,
                details={"expected_sha256": expected, "observed_sha256": actual},
            )
        digest = expected
    else:
        digest = actual
    updated["input_sha256"] = digest
    return updated


def verify_transfer_input(params: dict[str, Any]) -> str | None:
    """Fail closed unless a bound input file exists, is non-empty, and matches its digest."""
    input_file = params.get("input_file")
    if not input_file:
        return None
    expected_raw = params.get("input_sha256")
    if expected_raw is None or (isinstance(expected_raw, str) and not expected_raw.strip()):
        raise TGitlabError(
            "transfer_input_digest_missing",
            "Bound transfer-review input digest is missing",
            exit_code=EXIT_INVALID,
        )
    expected = normalize_input_sha256(expected_raw)
    actual = input_bytes_sha256(str(input_file))
    if actual != expected:
        raise TGitlabError(
            "transfer_input_digest_mismatch",
            f"Transfer-review input bytes digest mismatch: expected {expected}, observed {actual}",
            exit_code=EXIT_INVALID,
            details={"expected_sha256": expected, "observed_sha256": actual},
        )
    return actual


def prepare_bridge_transfer_params(
    params: dict[str, Any], *, cfg: dict[str, Any], op_id: str
) -> dict[str, Any]:
    """Prepare a bridge transfer-review request and bind its staged snapshot bytes."""
    if params.get("input_file"):
        return bind_transfer_input(params)
    from .transfer_review_input import prepare_bridge_transfer_input

    prepared = prepare_bridge_transfer_input(params, cfg=cfg, op_id=op_id)
    staged_input = prepared.get("input_file_dell")
    if not prepared.get("input_file_prestaged") or not staged_input:
        raise TGitlabError(
            "transfer_input_digest_missing",
            "Staged transfer-review input path is missing",
            exit_code=EXIT_INVALID,
        )
    actual = input_bytes_sha256(str(staged_input))
    supplied = prepared.get("input_sha256")
    if supplied is not None:
        expected = normalize_input_sha256(supplied)
        if actual != expected:
            raise TGitlabError(
                "transfer_input_digest_mismatch",
                f"Staged transfer-review input bytes changed: expected SHA-256 {expected}, observed {actual}",
                exit_code=EXIT_INVALID,
                details={"expected_sha256": expected, "observed_sha256": actual},
            )
        digest = expected
    else:
        digest = actual
    return {**prepared, "input_sha256": digest}


def stage_transfer_input_argv(
    params: dict[str, Any],
    *,
    cfg: dict[str, Any],
    op_id: str,
    stage_binary_file: Any,
    cleanup_staged_files: Any,
    staged_out: list[Path] | None,
) -> list[str]:
    """Stage a transfer-review snapshot and return argv entries with a bound digest."""
    expected_raw = params.get("input_sha256")
    expected = normalize_input_sha256(expected_raw) if expected_raw is not None else None
    if params.get("input_file_prestaged"):
        lenovo_in = str(params["input_file"])
        dell_ref = params.get("input_file_dell")
        local_staged = Path(str(dell_ref)) if dell_ref else None
        if staged_out is not None and local_staged is not None:
            staged_out.append(local_staged)
        if expected is None:
            raise TGitlabError(
                "transfer_input_digest_missing",
                "Staged transfer-review input digest is missing",
                exit_code=EXIT_INVALID,
            )
        if local_staged is None:
            raise TGitlabError(
                "transfer_input_digest_missing",
                "Staged transfer-review input bytes are unavailable for digest binding",
                exit_code=EXIT_INVALID,
            )
        actual = input_bytes_sha256(local_staged)
        if actual != expected:
            cleanup_staged_files([local_staged])
            raise TGitlabError(
                "transfer_input_digest_mismatch",
                f"Staged transfer-review input bytes changed: expected SHA-256 {expected}, observed {actual}",
                exit_code=EXIT_INVALID,
                details={"expected_sha256": expected, "observed_sha256": actual},
            )
        digest = expected
    else:
        original = Path(str(params["input_file"]))
        original_digest = input_bytes_sha256(original)
        if expected is not None and original_digest != expected:
            raise TGitlabError(
                "transfer_input_digest_mismatch",
                f"Transfer-review input bytes changed before staging: expected SHA-256 {expected}, observed {original_digest}",
                exit_code=EXIT_INVALID,
                details={"expected_sha256": expected, "observed_sha256": original_digest},
            )
        dell_in, lenovo_in = stage_binary_file(local_file=original, cfg=cfg, op_id=op_id)
        if staged_out is not None:
            staged_out.append(dell_in)
        digest = expected if expected is not None else original_digest
        actual = input_bytes_sha256(dell_in)
        if actual != digest:
            cleanup_staged_files([dell_in])
            raise TGitlabError(
                "transfer_input_digest_mismatch",
                f"Staged transfer-review input bytes changed: expected SHA-256 {digest}, observed {actual}",
                exit_code=EXIT_INVALID,
                details={"expected_sha256": digest, "observed_sha256": actual},
            )
    return ["--input-file", lenovo_in, "--input-sha256", digest]
