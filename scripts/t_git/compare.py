"""Read-only reconciliation of one private GitHub PR and one corporate GitLab MR.

Pairing is proven by the existing private-mirror mapping (`mirror-mapping/1`),
never by a title, branch name guess, or commit-subject search. Each side is
read through its own authenticated client, and the digest used for patch
equivalence is computed independently on each side.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Sequence

from . import COMPARE_SCHEMA_VERSION
from .errors import (EXIT_BLOCKED, EXIT_OK, EXIT_UNKNOWN, TGitError,
                     next_action)
from .proc import Runner
from .readers import (parse_github_url, parse_gitlab_url, read_github_pr,
                      verify_github_repo)
from .readers_gitlab import read_gitlab_mr

_MIRROR_DIR = Path(__file__).resolve().parents[1] / "mirror_mr"
if str(_MIRROR_DIR) not in sys.path:
    sys.path.insert(0, str(_MIRROR_DIR))


def validate_pair(mapping_file: str | Path, gitlab_url: str, github_url: str) -> dict[str, Any]:
    from mirror_mr_common import Stop, load_mapping, resolve_mirror  # noqa: E402

    gitlab = parse_gitlab_url(gitlab_url)
    github = parse_github_url(github_url)
    try:
        mirror = resolve_mirror(load_mapping(Path(mapping_file)),
                                gitlab["host"], gitlab["project"])
    except Stop as stop:
        raise TGitError(f"pairing-{stop.reason}",
                        f"repository pairing is not configured: {stop.detail}",
                        exit_code=EXIT_BLOCKED,
                        hint="Add this GitLab host/project to the mirror mapping first.") from stop
    if mirror.lower() != github["repo"].lower():
        raise TGitError(
            "pairing-mismatch",
            f"GitLab {gitlab['project']} is mirrored to {mirror}, not {github['repo']}",
            exit_code=EXIT_BLOCKED,
            hint="Pass the PR that belongs to the configured private mirror.",
        )
    return {"gitlab": gitlab, "github": github, "mirror": mirror,
            "mapping": str(Path(mapping_file).absolute()),
            "matchedBy": "configured-repository-pair"}


def _orders(gh: dict[str, Any], gl: dict[str, Any]) -> dict[str, Any]:
    gh_order = gh["commits"].get("order") or []
    gl_order = gl["commits"].get("order") or []
    gh_ok = gh["commits"].get("evidence") != "unavailable"
    gl_ok = gl["commits"].get("evidence") != "unavailable"
    sha_equal = None
    subject_equal = None
    if gh_ok and gl_ok:
        sha_equal = [row["sha"] for row in gh_order] == [row["sha"] for row in gl_order]
        subject_equal = ([row["subject"] for row in gh_order]
                         == [row["subject"] for row in gl_order])
    return {
        "github": gh["commits"],
        "gitlab": gl["commits"],
        "shaOrderEqual": sha_equal,
        "subjectOrderEqual": subject_equal,
        "evidence": "independent" if (gh_ok and gl_ok) else "unavailable",
    }


def _equivalence(gh: dict[str, Any], gl: dict[str, Any]) -> dict[str, Any]:
    gh_head, gl_head = gh.get("headSha") or "", gl.get("headSha") or ""
    gh_base, gl_base = gh.get("baseSha") or "", gl.get("baseSha") or ""
    if not gh_head or not gl_head:
        return {"verdict": "unavailable", "headShaEqual": None, "baseShaEqual": None,
                "patchEqual": None, "reason": "one side has no proven head SHA"}
    head_equal = gh_head == gl_head
    base_equal = bool(gh_base and gl_base and gh_base == gl_base)
    if head_equal:
        return {"verdict": "exact", "headShaEqual": True, "baseShaEqual": base_equal,
                "patchEqual": True if base_equal else None,
                "reason": "head SHAs are identical" if base_equal
                else "head SHAs are identical; base SHAs differ"}
    gh_patch = gh["patch"].get("normalized")
    gl_patch = gl["patch"].get("normalized")
    if (gh_patch and gl_patch and gh_patch.get("digest")
            and gl_patch.get("digest")):
        equal = gh_patch.get("digest") == gl_patch.get("digest")
        return {"verdict": "patch-equivalent" if equal else "divergent",
                "headShaEqual": False, "baseShaEqual": base_equal,
                "patchEqual": equal,
                "patchDigest": {"github": gh_patch.get("digest"),
                                "gitlab": gl_patch.get("digest")},
                "reason": ("normalized changed content is identical after rebase" if equal
                           else "normalized changed content differs")}
    reasons = [f"{side}:{data['patch'].get('reason') or 'no-patch'}"
               for side, data in (("github", gh), ("gitlab", gl))
               if not data["patch"].get("normalized")]
    return {"verdict": "unavailable", "headShaEqual": False, "baseShaEqual": base_equal,
            "patchEqual": None, "reason": "; ".join(reasons) or "patch evidence unavailable"}


def compare(*, gitlab_url: str, github_url: str, mapping_file: str | Path,
            runner: Runner, scripts_dir: Path, repo: Path | None = None,
            common: Sequence[str] = ()) -> tuple[dict[str, Any], int]:
    pairing = validate_pair(mapping_file, gitlab_url, github_url)
    mirror_proof = verify_github_repo(pairing["github"]["host"],
                                      pairing["mirror"], runner)
    pairing = {**pairing, "githubRepository": mirror_proof}
    gh = read_github_pr(github_url, runner)
    gl = read_gitlab_mr(gitlab_url, runner, scripts_dir=scripts_dir,
                        common=common, repo=repo)
    equivalence = _equivalence(gh, gl)
    orders = _orders(gh, gl)
    verdict = equivalence["verdict"]

    next_candidates: list[dict[str, Any]] = []
    if verdict == "divergent":
        next_candidates.append(next_action(
            "inspect", f"t-gitlab diff --url {gl['identity']['url']}",
            "Inspect the GitLab side of the divergence", url=gl["identity"]["url"]))
    elif verdict == "unavailable":
        next_candidates.append(next_action(
            "read", f"t-git compare --github-pr {gh['identity']['url']} "
                    f"--gitlab-mr {gl['identity']['url']} --mapping-file {pairing['mapping']} "
                    f"--repo <local-mirror>",
            "Pass a local mirror that holds both heads to prove order and patch content"))
    else:
        next_candidates.append(next_action(
            "review", f"t-gitlab overview --url {gl['identity']['url']}",
            "Review the corporate MR at the reconciled head", url=gl["identity"]["url"]))

    payload = {
        "schema": COMPARE_SCHEMA_VERSION,
        "ok": verdict in ("exact", "patch-equivalent"),
        "command": "compare",
        "pairing": pairing,
        "github": {
            "identity": gh["identity"], "state": gh["state"], "draft": gh["draft"],
            "ready": gh["ready"], "headSha": gh["headSha"], "baseSha": gh["baseSha"],
            "sourceRef": gh["sourceRef"], "targetRef": gh["targetRef"],
            "ci": gh["ci"], "patchEvidence": gh["patch"]["evidence"],
            "titleObserved": gh["title"],
        },
        "gitlab": {
            "identity": gl["identity"], "state": gl["state"], "draft": gl["draft"],
            "ready": gl["ready"], "headSha": gl["headSha"], "baseSha": gl["baseSha"],
            "startSha": gl.get("startSha"), "sourceRef": gl["sourceRef"],
            "targetRef": gl["targetRef"], "ci": gl["ci"],
            "patchEvidence": gl["patch"]["evidence"], "titleObserved": gl["title"],
        },
        "equivalence": equivalence,
        "commits": orders,
        "reviewState": {
            "github": {"draft": gh["draft"], "ready": gh["ready"], "state": gh["state"]},
            "gitlab": {"draft": gl["draft"], "ready": gl["ready"], "state": gl["state"]},
            "draftEqual": gh["draft"] == gl["draft"],
        },
        "next_actions": next_candidates,
    }
    if verdict in ("exact", "patch-equivalent"):
        return payload, EXIT_OK
    if verdict == "divergent":
        return payload, EXIT_BLOCKED
    return payload, EXIT_UNKNOWN
