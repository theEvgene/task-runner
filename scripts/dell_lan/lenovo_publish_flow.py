"""Bind and decode Dell-side MR description bytes."""

from pathlib import Path

from dell_lan_common import DETAIL_MAX, Stop, sha256_bytes


def load_description(request: dict, *, verify_binding: bool = False) -> str:
    """Verify and decode the exact description bytes observed on Dell."""

    path = Path(str(request.get("descriptionFile") or ""))
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise Stop("description-missing", detail=f"{path}: {error}"[:DETAIL_MAX])
    if verify_binding:
        actual_sha = sha256_bytes(raw)
        expected_bytes = request.get("descriptionBytes")
        expected_sha = request.get("descriptionSha256")
        if len(raw) != expected_bytes or actual_sha != expected_sha:
            raise Stop("description-digest-mismatch", detail=(
                f"bytes {len(raw)} != {expected_bytes} or sha256 "
                f"{actual_sha} != {expected_sha}")[:DETAIL_MAX])
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise Stop("description-invalid-utf8",
                   detail=f"{path}: {error}"[:DETAIL_MAX])
