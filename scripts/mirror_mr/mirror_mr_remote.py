"""Bind the mirror checkout's effective Git destinations to one mirror repo.

Git resolves ``remote.origin.url``, ``remote.origin.pushurl``,
``url.<base>.insteadOf`` and ``url.<base>.pushInsteadOf`` before transport.
Both the effective fetch URL and every effective push URL must resolve to the
exact repository named by the verified private mapping target, and there must
be exactly one fetch and one push destination.  The offline fixture seam may
use an absolute local bare repository whose trailing path components name the
same owner/repo.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dell_lan"))

from mirror_mr_common import DETAIL_MAX, MIRROR_RE, Stop  # noqa: E402
from dell_lan_common import git_ok  # noqa: E402

GITHUB_HOST = "github.com"


def _fail(detail: str):
    raise Stop("destination-unverified", detail=detail[:DETAIL_MAX])


def _wanted(mirror_repo: str) -> tuple[str, str]:
    if not isinstance(mirror_repo, str) or not MIRROR_RE.match(mirror_repo):
        _fail("mirror repository must be owner/repo")
    owner, repo = mirror_repo.split("/", 1)
    return owner.lower(), repo.lower()


def _repo_name(owner: str, repo: str) -> tuple[str, str]:
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo or not MIRROR_RE.match(f"{owner}/{repo}"):
        raise ValueError("unusable repository path")
    return owner.lower(), repo.lower()


def _github_repo(url: str) -> tuple[str, str] | None:
    text = url.strip()
    if not text or any(char in text for char in "\r\n\0"):
        return None
    if "://" in text:
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            return None
        if parts.password is not None:
            return None
        if parts.query or parts.fragment or parts.hostname is None:
            return None
        if parts.hostname.lower() != GITHUB_HOST:
            return None
        if parts.scheme == "https":
            if parts.username is not None or port is not None:
                return None
            path = parts.path
        elif parts.scheme == "ssh":
            if parts.username not in (None, "git") or port not in (None, 22):
                return None
            path = parts.path
        else:
            return None
        path = unquote(path)
    else:
        match = re.fullmatch(r"([^@/:]+)@github\.com:(.+)", text, re.IGNORECASE)
        if not match or match.group(1).lower() != "git":
            return None
        path = match.group(2)
    pieces = path.strip("/").split("/")
    if len(pieces) != 2 or any(not piece for piece in pieces):
        return None
    try:
        return _repo_name(*pieces)
    except ValueError:
        return None


def _local_fixture_repo(url: str) -> tuple[str, str] | None:
    text = url.strip()
    if not text or any(char in text for char in "\r\n\0"):
        return None
    if text.startswith("file://"):
        try:
            parts = urlsplit(text)
        except ValueError:
            return None
        if parts.username or parts.password or parts.query or parts.fragment:
            return None
        if parts.hostname not in (None, "", "localhost"):
            return None
        path = unquote(parts.path)
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
    else:
        if "://" in text:
            return None
        path = text
    normalized = path.replace("\\", "/")
    if normalized.startswith("//"):
        return None
    if not (normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized)):
        return None
    pieces = [piece for piece in normalized.split("/") if piece]
    if any(piece in (".", "..") for piece in pieces) or len(pieces) < 2:
        return None
    try:
        return _repo_name(pieces[-2], pieces[-1])
    except ValueError:
        return None


def _effective_urls(mirror: Path, args: tuple[str, ...], kind: str) -> list[str]:
    ok, output = git_ok(mirror, *args)
    if not ok:
        _fail(f"cannot read origin {kind} URL")
    return [line.strip() for line in output.splitlines() if line.strip()]


def require_private_mirror(github, mirror_repo: str) -> None:
    """Refuse unless the destination mirror is verified private."""

    try:
        visibility = github.repo_visibility(mirror_repo)
    except github.GithubError as error:
        raise Stop("destination-unverified", detail=(
            f"cannot verify mirror visibility for {mirror_repo}: "
            f"{str(error)[:DETAIL_MAX]}"))
    if visibility != "private":
        raise Stop("destination-not-private",
                   detail=f"{mirror_repo} is not private")


def verify_mirror_remote(mirror: Path, mirror_repo: str, *,
                         allow_local_fixture: bool = False) -> None:
    """Refuse unless origin has one fetch and one push URL, both naming mirror_repo."""

    wanted = _wanted(mirror_repo)
    for kind, args in (
        ("fetch", ("remote", "get-url", "--all", "origin")),
        ("push", ("remote", "get-url", "--push", "--all", "origin")),
    ):
        urls = _effective_urls(mirror, args, kind)
        if len(urls) != 1:
            _fail(f"origin must name exactly one {kind} destination")
        parsed = _github_repo(urls[0])
        if parsed is None and allow_local_fixture:
            parsed = _local_fixture_repo(urls[0])
        if parsed != wanted:
            _fail(f"origin {kind} URL does not name mirror {mirror_repo}")
