"""Parameter extraction and validation for pipeline-verify and mr-summary."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any

from .models import EXIT_INVALID, TGitlabError, parse_mr_url, validate_sha
from pipeline_observer.gate import GateInputError, parse_profile


def _read_verified_profile(profile_file: str, profile_sha256: str | None) -> tuple[Path, str]:
    try:
        profile_path = Path(profile_file).resolve()
        raw = profile_path.read_bytes()
    except OSError as exc:
        raise TGitlabError("profile_unreadable", "Cannot read required-check profile", exit_code=EXIT_INVALID) from exc
    digest = hashlib.sha256(raw).hexdigest()
    if profile_sha256 and profile_sha256.lower() != digest:
        raise TGitlabError("profile_digest_mismatch", "Required-check profile bytes have changed", exit_code=EXIT_INVALID)
    try:
        parse_profile(raw, profile_path)
    except GateInputError as exc:
        raise TGitlabError("invalid_profile", str(exc)[:300], exit_code=EXIT_INVALID) from exc
    return profile_path, digest


def pipeline_verify_params(args: argparse.Namespace) -> dict[str, Any]:
    max_polls = getattr(args, "max_polls", None)
    interval = getattr(args, "interval_seconds", None)
    if max_polls is not None and not 1 <= max_polls <= 60 or interval is not None and not 0 <= interval <= 60:
        raise TGitlabError("invalid_monitor_options", "max-polls must be 1-60 and interval-seconds 0-60", exit_code=EXIT_INVALID)
    if not args.profile_file:
        raise TGitlabError("missing_profile", "--profile-file is required", exit_code=EXIT_INVALID)
    profile_path, digest = _read_verified_profile(args.profile_file, args.profile_sha256)
    return {
        "url": parse_mr_url(args.url or "")["url"],
        "expected_sha": validate_sha(args.expected_sha or ""),
        "profile_file": str(profile_path),
        "profile_sha256": digest,
        **({"max_polls": max_polls} if max_polls is not None else {}),
        **({"interval_seconds": interval} if interval is not None else {}),
        "plan": bool(args.plan),
    }


def mr_summary_params(args: argparse.Namespace) -> dict[str, Any]:
    raw_urls = args.url
    if isinstance(raw_urls, str):
        raw_urls = [raw_urls]
    if not isinstance(raw_urls, list) or not raw_urls:
        raise TGitlabError("missing_url", "mr-summary requires at least one --url", exit_code=EXIT_INVALID)
    max_mrs = args.max_mrs if getattr(args, "max_mrs", None) is not None else 20
    if not 1 <= max_mrs <= 50:
        raise TGitlabError("invalid_max_mrs", "--max-mrs must be 1-50", exit_code=EXIT_INVALID)
    urls: list[str] = []
    for raw in raw_urls:
        canonical = parse_mr_url(raw)["url"]
        if canonical not in urls:
            urls.append(canonical)
    if len(urls) > max_mrs:
        raise TGitlabError(
            "too_many_mrs",
            f"Selector contains {len(urls)} MRs but --max-mrs is {max_mrs}",
            exit_code=EXIT_INVALID,
        )
    out: dict[str, Any] = {"url": urls, "max_mrs": max_mrs, "plan": bool(args.plan)}
    if args.profile_file:
        profile_path, digest = _read_verified_profile(args.profile_file, args.profile_sha256)
        out.update(profile_file=str(profile_path), profile_sha256=digest)
    return out
