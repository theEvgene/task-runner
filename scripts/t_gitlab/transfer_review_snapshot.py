from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .models import EXIT_INVALID, TGitlabError

INPUT_SCHEMA = "t-gitlab/transfer-review-input/1"


def _input_error(message: str, details: dict[str, Any] | None = None) -> TGitlabError:
    return TGitlabError("transfer_input_invalid", message, exit_code=EXIT_INVALID, details=details or {})


def _read_snapshot(path: str, digest: str | None = None) -> dict[str, Any]:
    try:
        payload = Path(path).read_bytes()
        if digest and hashlib.sha256(payload).hexdigest() != digest.lower():
            raise TGitlabError("transfer_input_digest_mismatch", "Snapshot changed before parsing", exit_code=EXIT_INVALID)
        raw = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _input_error(f"--input-file is not valid UTF-8: {path}", {"error": str(exc)}) from exc
    except OSError as exc:
        raise TGitlabError("transfer_input_unreadable", f"Cannot read --input-file {path}: {exc}", exit_code=EXIT_INVALID) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _input_error(f"--input-file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise _input_error("--input-file must contain a JSON object")
    schema = data.get("schema")
    if schema not in (None, INPUT_SCHEMA):
        raise _input_error(f"Unsupported input schema {schema!r}; expected {INPUT_SCHEMA}")
    return data
