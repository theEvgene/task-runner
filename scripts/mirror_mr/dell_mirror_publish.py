"""Dell side: publish the observed revisions and reconcile the GitHub PR.

Companion to `dell_mirror_import.py` (the single entry point of the Dell
import job). This module holds the steps that mutate the mirror or GitHub:
the compare-and-swap ref reconciliation (fast-forward target only, never a
force-push), the push with immediate `ls-remote` readback, and the
find-before-create PR adoption plus equivalence readback.

Split out so both driver modules stay under the per-file token budget;
behavior is unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dell_lan"))

from mirror_mr_common import DETAIL_MAX, Stop  # noqa: E402
from mirror_mr_remote import verify_mirror_remote  # noqa: E402
from dell_lan_common import git_ok  # noqa: E402

ZERO_OID = "0" * 40


def worktree_dirty(mirror: Path, branch: str) -> bool | None:
    """True when a worktree checked out at `branch` has edits, False when
    clean or absent, None when unreadable (fail closed by the caller)."""

    ok, output = git_ok(mirror, "worktree", "list", "--porcelain")
    if not ok:
        return None
    for block in output.split("\n\n"):
        path = branch_name = None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):].strip()
            elif line.startswith("branch "):
                branch_name = line[len("branch "):].strip()
                if branch_name.startswith("refs/heads/"):
                    branch_name = branch_name[len("refs/heads/"):]
        if branch_name == branch and path:
            status, text = git_ok(Path(path), "status", "--porcelain")
            if not status:
                return None
            return bool(text.strip())
    return False


def branch_checked_out(mirror: Path, branch: str) -> bool | None:
    """True when any worktree has `branch` checked out, False when absent.

    Returns None when the worktree list is unreadable (fail closed). A clean
    checkout still counts as present: moving its branch with `update-ref`
    would leave the working tree behind, so the caller refuses even a clean
    checkout rather than surprising the operator.
    """

    ok, output = git_ok(mirror, "worktree", "list", "--porcelain")
    if not ok:
        return None
    for block in output.split("\n\n"):
        branch_name = None
        for line in block.splitlines():
            if line.startswith("branch "):
                branch_name = line[len("branch "):].strip()
                if branch_name.startswith("refs/heads/"):
                    branch_name = branch_name[len("refs/heads/"):]
        if branch_name == branch:
            return True
    return False


def reconcile_refs(mirror: Path, exported: dict,
                   allow_source_ff: bool = False) -> dict:
    """Move the two mirror refs to the observed SHAs; never force-push.

    Target: create or fast-forward only. Source: create or confirm equal;
    any other existing source ref is a conflict that stops the run, except
    on the explicit refresh route where a fast-forward source ref is moved
    by compare-and-swap.  A non-descendant source ref is always refused.
    """

    moved = {}
    for role, branch_key, sha_key in (
            ("target", "targetBranch", "targetSha"),
            ("source", "sourceBranch", "sourceSha")):
        branch = exported[branch_key]
        want = exported[sha_key].lower()
        ref = f"refs/heads/{branch}"
        ok, current = git_ok(mirror, "rev-parse", "--verify", ref)
        current = current.strip().lower() if ok else None
        if current == want:
            moved[role] = {"updated": False, "previous": current}
            continue
        checked_out = branch_checked_out(mirror, branch)
        if checked_out is None:
            raise Stop("worktree-unreadable", detail=f"cannot read worktree for {branch}")
        if checked_out:
            raise Stop("worktree-checked-out", detail=(
                f"{branch} is checked out; refusing to move it under a worktree"))
        dirty = worktree_dirty(mirror, branch)
        if dirty is None:
            raise Stop("worktree-unreadable", detail=f"cannot read worktree for {branch}")
        if dirty:
            raise Stop("worktree-dirty", detail=f"{branch} worktree has edits")
        if current is None:
            ok, failure = git_ok(mirror, "update-ref", ref, want, ZERO_OID)
            if not ok:
                raise Stop("ref-owned", detail=failure[:DETAIL_MAX])
            moved[role] = {"updated": True, "previous": None}
        elif role == "target":
            ok, _ = git_ok(mirror, "merge-base", "--is-ancestor", current, want)
            if not ok:
                raise Stop("target-not-fast-forward", detail=(
                    f"mirror {branch} is at {current[:12]}, observed {want[:12]} "
                    "is not its descendant"))
            ok, failure = git_ok(mirror, "update-ref", ref, want, current)
            if not ok:
                raise Stop("ref-owned", detail=failure[:DETAIL_MAX])
            moved[role] = {"updated": True, "previous": current}
        elif allow_source_ff:
            ok, _ = git_ok(mirror, "merge-base", "--is-ancestor", current, want)
            if not ok:
                raise Stop("source-ref-conflict", detail=(
                    f"mirror {branch} is at {current[:12]}, observed {want[:12]} "
                    "is not its descendant; refusing to overwrite"))
            ok, failure = git_ok(mirror, "update-ref", ref, want, current)
            if not ok:
                raise Stop("ref-owned", detail=failure[:DETAIL_MAX])
            moved[role] = {"updated": True, "previous": current}
        else:
            raise Stop("source-ref-conflict", detail=(
                f"mirror {branch} is at {current[:12]}, observed {want[:12]}; "
                "refusing to overwrite"))
    return moved


def read_remote_refs(mirror: Path, branches: set[str], *,
                     mirror_repo: str | None = None,
                     allow_local_fixture: bool = False) -> dict:
    if mirror_repo is not None:
        verify_mirror_remote(mirror, mirror_repo,
                             allow_local_fixture=allow_local_fixture)
    ok, output = git_ok(mirror, "ls-remote", "--heads", "origin")
    if not ok:
        raise Stop("remote-unreadable", detail=output[:DETAIL_MAX])
    refs: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("refs/heads/"):
            name = parts[1][len("refs/heads/"):]
            if name in branches:
                refs[name] = parts[0].lower()
    return refs


def push_refs(mirror: Path, exported: dict, *,
              mirror_repo: str | None = None,
              allow_local_fixture: bool = False) -> dict:
    if mirror_repo is not None:
        verify_mirror_remote(mirror, mirror_repo,
                             allow_local_fixture=allow_local_fixture)
    branches = [exported["targetBranch"], exported["sourceBranch"]]
    ok, failure = git_ok(mirror, "push", "origin", *branches)
    observed = read_remote_refs(
        mirror, set(branches), mirror_repo=mirror_repo,
        allow_local_fixture=allow_local_fixture)
    if not ok:
        raise Stop("push-failed", detail=(
            f"{failure[:DETAIL_MAX]}; remote now {observed}"))
    for branch, want_key in ((exported["targetBranch"], "targetSha"),
                             (exported["sourceBranch"], "sourceSha")):
        if observed.get(branch) != exported[want_key].lower():
            raise Stop("push-unknown", verdict="unknown", code=3, detail=(
                f"remote {branch} is {observed.get(branch)} "
                f"!= {exported[want_key].lower()} after push"))
    return observed


def mirror_title(state: dict) -> str:
    return state.get("title") or f"Mirror {state.get('mrUrl') or ''}"


def mirror_body(state: dict) -> str:
    head, base = state["sourceBranch"], state["targetBranch"]
    return (f"Mirror of {state.get('mrUrl') or ''}\n\n"
            f"Source: {head}@{state['sourceSha']}\n"
            f"Target: {base}@{state['targetSha']}\n\n"
            f"{state.get('description') or ''}").strip() + "\n"


_SUPPORTED_PR_HOSTS = frozenset({"github.com", "github.fixture.invalid"})


def _parse_pr_number(value: object, label: str) -> int:
    """Parse a positive integer PR number or raise Stop."""
    if isinstance(value, bool):
        raise Stop("pr-conflict", detail=f"invalid {label} PR #{value!r}")
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise Stop("pr-conflict", detail=f"invalid {label} PR #{value!r}")
    if num <= 0:
        raise Stop("pr-conflict", detail=f"invalid {label} PR #{value!r}")
    return num


def _parse_pr_url(url: str, mirror_repo: str) -> int:
    """Validate exact scheme, host, repo path, and PR number; return PR number."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise Stop("pr-conflict", detail=f"invalid PR URL scheme: {url}")
    if parsed.netloc.lower() not in _SUPPORTED_PR_HOSTS:
        raise Stop("pr-conflict", detail=f"unsupported PR host in {url}")
    if parsed.query or parsed.fragment:
        raise Stop("pr-conflict", detail=f"unexpected query/fragment in {url}")
    parts = parsed.path.lstrip("/").rstrip("/").split("/")
    if len(parts) != 4 or parts[2] != "pull":
        raise Stop("pr-conflict", detail=f"invalid PR URL path: {url}")
    repo_path = f"{parts[0]}/{parts[1]}"
    if repo_path.lower() != mirror_repo.lower():
        raise Stop("pr-conflict", detail=f"PR {url} is not in {mirror_repo}")
    if not parts[3].isdigit() or int(parts[3]) <= 0:
        raise Stop("pr-conflict", detail=f"invalid PR number in {url}")
    return int(parts[3])


def verify_pr_identity(mirror_repo: str, state: dict, existing: dict | None,
                       target_url: str, record: dict, current: dict,
                       *, mode: str) -> None:
    """Fail-closed identity check before mutating an existing PR."""
    mr_url = state.get("mrUrl")
    if not mr_url:
        raise Stop("pr-conflict", detail="missing mrUrl in state")
    saved_url = str(state.get("prUrl") or "").rstrip("/")
    saved_num = (
        _parse_pr_number(state["prNumber"], "saved")
        if state.get("prNumber") is not None else None
    )
    if saved_url:
        saved_url_num = _parse_pr_url(saved_url, mirror_repo)
        if saved_num is not None and saved_url_num != saved_num:
            raise Stop("pr-conflict", detail=(
                f"saved PR {saved_url} != saved #{saved_num}"))
    if existing is not None:
        ex_url = str(existing.get("url") or "").rstrip("/")
        if ex_url:
            ex_url_num = _parse_pr_url(ex_url, mirror_repo)
            if saved_url and saved_url != ex_url:
                raise Stop("pr-conflict", detail=(
                    f"discovered PR {ex_url} != saved {saved_url}"))
            if saved_num is not None and ex_url_num != saved_num:
                raise Stop("pr-conflict", detail=(
                    f"discovered PR {ex_url} != saved #{saved_num}"))
        ex_num = (
            _parse_pr_number(existing["number"], "discovered")
            if existing.get("number") is not None else None
        )
        if saved_num is not None and ex_num is not None \
                and saved_num != ex_num:
            raise Stop("pr-conflict", detail=(
                f"discovered PR #{ex_num} != saved #{saved_num}"))
        if ex_url and ex_num is not None and ex_url_num != ex_num:
            raise Stop("pr-conflict", detail=(
                f"discovered PR {ex_url} != discovered #{ex_num}"))
    rec_url = str(record.get("url") or "").rstrip("/")
    tgt_url = str(target_url or "").rstrip("/")
    if rec_url and tgt_url and rec_url != tgt_url:
        raise Stop("pr-conflict", detail=(
            f"readback PR {rec_url} != target {tgt_url}"))
    check_url = rec_url or tgt_url
    if not check_url:
        raise Stop("pr-conflict", detail="missing PR URL")
    check_url_num = _parse_pr_url(check_url, mirror_repo)
    rec_num = (
        _parse_pr_number(record["number"], "readback")
        if record.get("number") is not None else None
    )
    if rec_num is not None and check_url_num != rec_num:
        raise Stop("pr-conflict", detail=(
            f"readback PR {check_url} != readback #{rec_num}"))
    if saved_num is not None and (
            rec_num is None or rec_num != saved_num):
        raise Stop("pr-conflict", detail=(
            f"readback PR #{rec_num} != saved #{saved_num}"))
    if existing is not None and existing.get("number") is not None:
        ex_num_val = _parse_pr_number(existing["number"], "discovered")
        if rec_num is None or rec_num != ex_num_val:
            raise Stop("pr-conflict", detail=(
                f"readback PR #{rec_num} != discovered #{ex_num_val}"))
    body_lines = (current.get("body") or "").splitlines()
    first_line = body_lines[0] if body_lines else ""
    if mode == "normal":
        expected_marker = f"Mirror of {mr_url}"
    elif mode == "history":
        expected_marker = f"Review copy of {mr_url} (merged, historical)."
    else:
        raise ValueError(f"unknown mode: {mode}")
    if first_line != expected_marker:
        raise Stop("pr-conflict", detail=(
            f"PR {check_url} does not carry expected MR marker"))


def adopt_or_create(github, mirror: Path, mirror_repo: str, state: dict) -> dict:
    """Find the existing PR or open exactly one, then prove equivalence."""

    head, base = state["sourceBranch"], state["targetBranch"]
    try:
        existing = github.find_open_pr(mirror_repo, head, base)
    except github.GithubError as error:
        raise Stop("pr-unreadable", detail=str(error)[:DETAIL_MAX])
    saved_url = state.get("prUrl")
    if existing is not None and saved_url \
            and existing["url"].rstrip("/") != saved_url.rstrip("/"):
        raise Stop("pr-conflict", detail=(
            f"discovered PR {existing['url']} != saved {saved_url}"))
    target_url = existing["url"] if existing is not None else saved_url
    if target_url:
        record, current = _read_and_verify(github, mirror, target_url, state)
        verify_pr_identity(mirror_repo, state, existing, target_url,
                           record, current, mode="normal")
        want_title = mirror_title(state)
        want_body = mirror_body(state)
        if (current.get("title") != want_title
                or (current.get("body") or "") != want_body):
            try:
                github.update_pr(mirror_repo, record["url"],
                                 title=want_title, body=want_body,
                                 expected_pr=current)
            except github.GithubError as error:
                if getattr(error, "prewrite_conflict", False):
                    raise Stop("pr-conflict", detail=str(error)[:DETAIL_MAX])
                raise Stop("pr-write-unknown", verdict="unknown", code=3,
                           detail=str(error)[:DETAIL_MAX])
            record, updated = _read_and_verify(
                github, mirror, record["url"], state)
            if (updated.get("title") != want_title
                    or (updated.get("body") or "") != want_body):
                raise Stop("pr-conflict", detail=(
                    "PR metadata readback did not match requested "
                    "title/body"))
        record["reconciled"] = True
        return record
    try:
        created = github.create_pr(mirror_repo, mirror_title(state),
                                   mirror_body(state), base, head)
    except github.GithubError as error:
        raise Stop("pr-write-unknown", verdict="unknown", code=3,
                   detail=str(error)[:DETAIL_MAX])
    record = read_and_compare(github, mirror, created["url"], state)
    record["number"] = created.get("number", record.get("number"))
    return record


def _read_and_verify(github, mirror: Path, url: str,
                     state: dict) -> tuple[dict, dict]:
    try:
        record = github.read_pr(url)
    except github.GithubError as error:
        raise Stop("pr-unreadable", detail=str(error)[:DETAIL_MAX])
    if str(record.get("state") or "").lower() not in ("open", "opened"):
        raise Stop("pr-conflict", detail=f"{url} is {record.get('state')}")
    if record.get("headRefName") != state["sourceBranch"] \
            or record.get("baseRefName") != state["targetBranch"]:
        raise Stop("pr-conflict", detail=f"{url} names another direction")
    if str(record.get("headRefOid") or "").lower() != state["sourceSha"]:
        raise Stop("pr-conflict", detail=f"{url} head is not {state['sourceSha'][:12]}")
    if str(record.get("baseRefOid") or "").lower() != state["targetSha"]:
        raise Stop("pr-conflict", detail=f"{url} base is not {state['targetSha'][:12]}")
    refs = github.mirror_refs(mirror)
    base_head = refs.get(state["targetBranch"])
    if base_head != state["targetSha"]:
        raise Stop("pr-conflict", detail=(
            f"mirror {state['targetBranch']} is {base_head} "
            f"!= {state['targetSha'][:12]}"))
    return {"url": record.get("url") or url, "number": record.get("number"),
            "comparison": "exact"}, record


def read_and_compare(github, mirror: Path, url: str, state: dict) -> dict:
    return _read_and_verify(github, mirror, url, state)[0]
