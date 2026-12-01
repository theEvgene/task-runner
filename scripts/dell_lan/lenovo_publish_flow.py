"""Dell-side MR content helpers (t-gitlab era, no external flow).

The retired gitlab-mr-flow publication flow (``publish_mr``,
``mr_identity``, ``remove_draft``) is gone. Corporate GitLab MR writes
now run through ``t-gitlab`` on Lenovo (``create-mr``/``set-draft`` with
readback); this module keeps only the pure Dell-side helpers that shape
those inputs:

- ``missing_mr_fields`` (required MR metadata before ``t-gitlab
  create-mr``),
- ``load_description`` (exact UTF-8 description bytes bound by the
  request digest),
- ``expected_ready_title`` / ``descriptions_match`` (exact title and
  byte-for-byte description criteria reused by ``t-gitlab`` readbacks).

Flow-backed readers and writers (``load_flow``, ``publish_draft``,
``capture``, ``undraft_mr``, ``verify_description``,
``require_ready_identity``, paged finders) are retired stubs: they fail
closed with ``retired-use-t-gitlab`` so stale callers surface instead
of loading another checkout.
"""

from __future__ import annotations

import re
from pathlib import Path

from dell_lan_common import DETAIL_MAX, Stop, sha256_bytes


def missing_mr_fields(request: dict) -> list[str]:
    """Metadata absent from a request that would need to create an MR."""

    missing = []
    if request.get("changeType") not in ("feat", "fix"):
        missing.append("changeType")
    key = str(request.get("jiraKey") or "")
    if not key or not re.fullmatch(r"[A-Z][A-Z0-9]*-[1-9][0-9]*", key):
        missing.append("jiraKey")
    subject = str(request.get("subject") or "")
    if not subject.strip() or "\n" in subject or "\r" in subject:
        missing.append("subject")
    description_file = request.get("descriptionFile")
    description_text = request.get("descriptionText")
    if not description_file:
        missing.append("descriptionFile")
    elif isinstance(description_text, str):
        if not description_text.strip():
            missing.append("descriptionFile")
    else:
        try:
            text = Path(str(description_file)).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            missing.append("descriptionFile")
        else:
            if not text.strip():
                missing.append("descriptionFile")
    return missing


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


def expected_ready_title(request: dict) -> str:
    """The Ready title, without the ``Draft: `` prefix."""

    return f"{request['changeType']}({request['jiraKey']}): {request['subject']}"


def descriptions_match(served: str, expected: str) -> bool:
    """Byte-for-byte equality of the served MR description."""

    return served == expected


def _retired(name: str):
    raise Stop("retired-use-t-gitlab", detail=(
        f"{name} is retired: run MR writes through t-gitlab "
        "(create-mr/set-draft) via the signed transport")[:DETAIL_MAX])


def load_flow(flow_dir: Path):  # noqa: D103 - retired stub
    _retired("load_flow")


def find_open_mr(*args, **kwargs):  # noqa: D103 - retired stub
    _retired("find_open_mr")


def publish_draft(*args, **kwargs):  # noqa: D103 - retired stub
    _retired("publish_draft")


def capture(*args, **kwargs):  # noqa: D103 - retired stub
    _retired("capture")


def undraft_mr(*args, **kwargs):  # noqa: D103 - retired stub
    _retired("undraft_mr")


def verify_description(*args, **kwargs):  # noqa: D103 - retired stub
    _retired("verify_description")


def require_ready_identity(*args, **kwargs):  # noqa: D103 - retired stub
    _retired("require_ready_identity")
