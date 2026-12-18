#!/usr/bin/env python3
"""Lenovo side: observe one open GitLab MR and export its revisions (issue #142).

Runs as the single command of a signed LAN job. It reads a request file from
the shared LAN path, re-hashes it against the SHA-256 that travelled inside
the MAC-bound job payload, observes the MR through the canonical t-gitlab
transport (``GitLabClient`` over Lenovo ``dp glab api``), resolves the exact
source/target revisions against the Lenovo remote, exports both as one
hashed git bundle plus its ``git-bundle-manifest/1`` manifest, re-observes
the MR, and refuses a moved MR instead of snapshotting it. The manifest is
declared as a return file so a small MAC-bound artefact also comes back
in-band while the bundle itself stays on the share.

Hermetic tests set ``MIRROR_FIXTURE_GITLAB`` to a JSON stub file; the stub
answers the same two reads (MR record, branch tip) from data. Production
never sets it and always uses the live t-gitlab transport.

Nothing here publishes, pushes, merges, or edits GitLab. A refusal deletes
the bundle and manifest this run staged, so a failed observation leaves no
partial artefact behind.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dell_lan"))

from mirror_mr_common import (DETAIL_MAX, EXPORT_SCHEMA, REQUEST_SCHEMA, SHA_RE,
                              Stop, check_branch, parse_mr_url)
from mirror_mr_utf8 import configure_stdio
from lenovo_mr_discussions import read_discussions  # noqa: E402
from dell_lan_common import (git, git_ok, load_json, manifest_digest, now_iso,
                             safe_name, sha256_bytes, sha256_file,
                             write_json_atomic)  # noqa: E402
from urllib.parse import quote as _quote, unquote as _unquote


def parse(argv=None):
    parser = argparse.ArgumentParser(prog="lenovo_mr_export.py", description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--request-sha256", required=True)
    parser.add_argument("--flow-dir", default=None,
                        help="retired: MR reads use the t-gitlab transport "
                             "(GitLabClient over dp glab api)")
    return parser.parse_args(argv)


def validated(request_path: Path, expected_digest: str) -> dict:
    raw = request_path.read_bytes()
    if sha256_bytes(raw) != (expected_digest or "").lower():
        raise Stop("request-digest-mismatch",
                   detail=f"{sha256_bytes(raw)} != {expected_digest}")
    request = load_json(request_path, "request-malformed")
    if request.get("schema") != REQUEST_SCHEMA:
        raise Stop("request-malformed", detail=f"expected {REQUEST_SCHEMA}")
    for name in ("bundleName", "manifestName"):
        if not safe_name(str(request.get(name) or "")):
            raise Stop("request-malformed", detail=f"{name} must be one contained file")
    if not str(request.get("mrUrl") or "").startswith("https://"):
        raise Stop("request-malformed", detail="mrUrl must be https")
    shared = Path(str(request.get("shared") or ""))
    if not shared.is_dir():
        raise Stop("shared-unavailable", detail=str(shared)[:DETAIL_MAX])
    return request


def _fixture_transport(path: str):
    """Data-only stub answering the MR + branch-tip reads for hermetic tests."""

    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Stop("mr-unreadable",
                   detail=f"fixture stub unreadable: {error}"[:DETAIL_MAX])
    if not isinstance(state, dict):
        raise Stop("mr-unreadable", detail="fixture stub is not a JSON object")
    records = state.get("mrs")
    if not isinstance(records, dict):
        raise Stop("mr-unreadable", detail="fixture stub has no mrs object")
    tips = state.get("liveTips")
    if tips is not None and not isinstance(tips, dict):
        raise Stop("mr-unreadable", detail="fixture stub liveTips is not an object")

    def get(host: str, api_path: str):
        clean = api_path.split("?", 1)[0].rstrip("/")
        if clean.endswith("/discussions") and "/merge_requests/" in clean:
            middle = clean.split("/merge_requests/", 1)[1]
            iid = middle.split("/", 1)[0]
            record = records.get(iid) or records.get(int(iid))
            if not isinstance(record, dict):
                raise Stop("discussions-unreadable",
                           detail=f"fixture stub has no MR !{iid}")
            value = record.get("discussions")
            if value is None:
                value = (state.get("discussions") or {}).get(str(iid), [])
            return value
        if "/merge_requests/" in api_path and clean.rsplit("/", 1)[-1].isdigit():
            iid = clean.rsplit("/", 1)[-1]
            record = records.get(iid) or records.get(int(iid))
            if not isinstance(record, dict):
                raise Stop("mr-unreadable",
                           detail=f"fixture stub has no MR !{iid}")
            return dict(record)
        if "/repository/branches/" in api_path:
            branch = _unquote(api_path.rsplit("/", 1)[-1])
            tip = (tips or {}).get(branch)
            if not tip:
                raise Stop("mr-unreadable", detail=(
                    f"fixture stub has no live tip for {branch}"))
            return {"commit": {"id": tip}}
        raise Stop("mr-unreadable",
                   detail=f"fixture stub cannot serve {api_path}"[:DETAIL_MAX])

    return get


def load_transport():
    """The MR read callable: live t-gitlab transport, or the test stub."""

    stub = os.environ.get("MIRROR_FIXTURE_GITLAB", "")
    if stub:
        return _fixture_transport(stub)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from t_gitlab.gitlab_client import GitLabClient  # type: ignore[import-not-found]
    except Exception as error:
        raise Stop("reader-unavailable", detail=(
            f"t-gitlab transport unavailable: {error}")[:DETAIL_MAX])
    client = GitLabClient()

    def get(host: str, api_path: str):
        try:
            return client.get(host, api_path.lstrip("/"))
        except Exception as error:
            raise Stop("mr-unreadable",
                       detail=f"GitLab read failed: {error}"[:DETAIL_MAX])

    return get


def read_mr(request: dict, get) -> dict:
    """The current MR identity: status, branches, and revisions.

    ``get`` is the t-gitlab read callable ``(host, api_path) -> record``.
    """

    host = request["gitlabHost"]
    project = request["gitlabProject"]
    iid = request["mrIid"]
    endpoint = (f"projects/{_enc_project(project)}"
                f"/merge_requests/{int(iid)}")
    record = get(host, endpoint)
    if not isinstance(record, dict):
        raise Stop("mr-unreadable", detail="GitLab API returned no MR record")
    target_branch = str(record.get("target_branch") or "")
    if not target_branch:
        # Legacy flat fixture shape without branch names cannot route here.
        return normalise(record, request)
    live_tip = fetch_branch_tip(request, get, target_branch)
    return normalise(record, request, live_tip)


def normalise(record: dict, request: dict | None = None,
                live_target_sha: str | None = None) -> dict:
    status = str(record.get("status") or record.get("state") or "").lower()
    if status not in ("opened", "open"):
        raise Stop("mr-not-open", detail=f"MR state is {status or 'unknown'}")
    source = check_branch(str(record.get("sourceBranch")
                              or record.get("source_branch") or ""), "source branch")
    target = check_branch(str(record.get("targetBranch")
                              or record.get("target_branch") or ""), "target branch")
    if request is not None:
        _check_identity(record, request)
    diff_refs = record.get("diff_refs") \
        if isinstance(record.get("diff_refs"), dict) else {}
    head_candidates = {
        str(record.get("sha") or "").lower(),
        str(record.get("head_sha") or "").lower(),
        str(diff_refs.get("head_sha") or "").lower(),
        str(record.get("sourceSha") or record.get("source_sha") or "").lower(),
    } - {""}
    if len(head_candidates) > 1:
        raise Stop("mr-moved", detail=(
            "MR head moved between reads; re-read before any retry"))
    source_sha = next(iter(head_candidates), "")
    if live_target_sha:
        target_sha = live_target_sha.lower()
    else:
        target_sha = str(record.get("targetSha") or record.get("target_sha")
                         or "").lower()
    if not SHA_RE.match(source_sha):
        raise Stop("mr-unreadable", detail="reader returned no exact revisions")
    if not SHA_RE.match(target_sha or ""):
        # diff_refs.base_sha/start_sha record the diff base, not the live
        # target tip; refusing is correct until the live tip is known.
        raise Stop("mr-unreadable", detail=(
            "live target tip is unknown; diff_refs base is not the target"))
    title = str(record.get("title") or "")
    draft = bool(record.get("draft") or record.get("work_in_progress")
                 or title.lower().startswith(("draft:", "wip:")))
    observed = {"status": "opened",
                "title": title,
                "description": str(record.get("description") or ""),
                "draft": draft,
                "sourceBranch": source, "targetBranch": target,
                "sourceSha": source_sha, "targetSha": target_sha}
    file_lines = record.get("file_lines", record.get("fileLines"))
    if isinstance(file_lines, dict):
        observed["fileLines"] = file_lines
    return observed


def _check_identity(record: dict, request: dict) -> None:
    want_iid = int(request.get("mrIid"))
    got_iid = record.get("iid")
    if got_iid is not None and int(got_iid) != want_iid:
        raise Stop("mr-unreadable", detail=(
            f"MR iid {got_iid} != requested {want_iid}"))
    web_url = str(record.get("web_url") or "")
    if web_url:
        try:
            meta = parse_mr_url(web_url)
        except Stop:
            raise Stop("mr-unreadable", detail="MR web_url is not usable")
        if meta["iid"] != want_iid or meta["host"] != request["gitlabHost"] \
                or meta["project"].lower() != request["gitlabProject"].lower():
            raise Stop("mr-unreadable", detail=(
                f"MR {web_url} != requested {request.get('mrUrl')}"))


def _enc_project(project: str) -> str:
    return _quote(project, safe="")


def _git_blob_lines(checkout: Path, revision: str, path: str) -> list[str] | None:
    """Read one file's lines from the exact pinned commit object, or None."""

    try:
        proc = subprocess.run(
            ["git", "-C", str(checkout), "cat-file", "blob",
             f"{revision}:{path}"],
            capture_output=True, check=False)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def anchored_file_lines(checkout: Path, revision: str,
                        discussions: list[dict]) -> dict[str, dict[str, str]]:
    """Snapshot only referenced anchored lines from the pinned source commit.

    Each referenced path maps its referenced 1-based line numbers (as compact
    JSON keys) to their text. Missing files/lines stay absent so the
    discussion planner marks them stale instead of trusting an optional API
    ``file_lines`` payload.
    """

    referenced: dict[str, set[int]] = {}
    for discussion in discussions or []:
        if not isinstance(discussion, dict):
            continue
        for note in discussion.get("notes") or []:
            if not isinstance(note, dict):
                continue
            anchor = note.get("anchor")
            if not isinstance(anchor, dict):
                continue
            path = str(anchor.get("path") or "")
            if not path:
                continue
            wanted = referenced.setdefault(path, set())
            try:
                line = int(anchor.get("line"))
            except (TypeError, ValueError):
                continue
            if line > 0:
                wanted.add(line)
    file_lines: dict[str, dict[str, str]] = {}
    for path, wanted in referenced.items():
        lines = _git_blob_lines(checkout, revision, path)
        if lines is None:
            continue
        file_lines[path] = {
            str(number): lines[number - 1]
            for number in sorted(wanted)
            if 1 <= number <= len(lines)
        }
    return file_lines


def fetch_branch_tip(request: dict, get, branch: str) -> str:
    endpoint = (f"projects/{_enc_project(request['gitlabProject'])}"
                f"/repository/branches/{_quote(branch, safe='')}")
    data = get(request["gitlabHost"], endpoint)
    if not isinstance(data, dict):
        raise Stop("mr-unreadable", detail=(
            f"live target branch {branch} has no commit id"))
    commit = data.get("commit") if isinstance(data.get("commit"), dict) else {}
    tip = str(commit.get("id") or data.get("commit_id") or "").lower()
    if not SHA_RE.match(tip):
        raise Stop("mr-unreadable", detail=(
            f"live target branch {branch} has no commit id"))
    return tip


def resolve(request: dict, observed: dict) -> dict:
    """Bind the observed branches to exact remote revisions."""

    checkout = Path(request["lenovoCheckout"])
    if not checkout.is_dir():
        raise Stop("checkout-unavailable", detail=str(checkout)[:DETAIL_MAX])
    refs: dict[str, str] = {}
    for branch in (observed["sourceBranch"], observed["targetBranch"]):
        ok, output = git_ok(checkout, "ls-remote", "origin", f"refs/heads/{branch}")
        if not ok:
            raise Stop("remote-unreadable", detail=output[:DETAIL_MAX])
        lines = [line.split()[0].lower() for line in output.splitlines() if line.strip()]
        if not lines:
            raise Stop("branch-missing", detail=f"origin has no refs/heads/{branch}")
        refs[branch] = lines[0]
    if refs[observed["sourceBranch"]] != observed["sourceSha"] \
            or refs[observed["targetBranch"]] != observed["targetSha"]:
        raise Stop("mr-moved", detail=(
            f"metadata {observed['sourceSha'][:12]}/{observed['targetSha'][:12]} "
            f"!= remote {refs[observed['sourceBranch']][:12]}/"
            f"{refs[observed['targetBranch']][:12]}; re-read before any retry"))
    return refs


def export(request: dict, observed: dict) -> dict:
    shared = Path(request["shared"])
    checkout = Path(request["lenovoCheckout"])
    token = request["token"]
    tmp = f"refs/tmp/mirror-mr/{token}"
    src_ref, tgt_ref = f"{tmp}/source", f"{tmp}/target"
    try:
        ok, failure = git_ok(checkout, "fetch", "-q", "origin",
                             f"refs/heads/{observed['sourceBranch']}:{src_ref}",
                             f"refs/heads/{observed['targetBranch']}:{tgt_ref}")
        if not ok:
            raise Stop("remote-unreadable", detail=failure[:DETAIL_MAX])
        for ref, want in ((src_ref, observed["sourceSha"]),
                          (tgt_ref, observed["targetSha"])):
            if git(checkout, "rev-parse", "--verify", f"{ref}^{{commit}}").lower() != want:
                raise Stop("mr-moved", detail=f"{ref} no longer resolves to {want[:12]}")
        bundle = shared / request["bundleName"]
        if bundle.exists():
            raise Stop("artifact-exists", detail=f"refusing to replace {bundle.name}")
        git(checkout, "bundle", "create", str(bundle), src_ref, tgt_ref)
        ok, listed = git_ok(checkout, "bundle", "list-heads", str(bundle))
        if not ok:
            raise Stop("bundle-unreadable", detail=listed[:DETAIL_MAX])
        heads = [line.split()[0].lower() for line in listed.splitlines() if line.strip()]
        for want in (observed["sourceSha"], observed["targetSha"]):
            if want not in heads:
                raise Stop("bundle-tip-mismatch", detail=f"{want[:12]} not in bundle")
        data = bundle.read_bytes()
        files = [{"path": bundle.name, "sha256": sha256_bytes(data), "bytes": len(data)}]
        manifest = {"version": "git-bundle-manifest/1",
                    "revs": f"{observed['sourceSha']} {observed['targetSha']}",
                    "bundle": bundle.name, "files": files,
                    "manifestDigest": manifest_digest(files)}
        manifest_path = shared / request["manifestName"]
        if manifest_path.exists():
            raise Stop("artifact-exists", detail=f"refusing to replace {manifest_path.name}")
        write_json_atomic(manifest_path, manifest)
        ok, base = git_ok(checkout, "merge-base",
                           observed["targetSha"], observed["sourceSha"])
        ancestry = "connected" if ok else "disjoint"
        return {"bundle": bundle, "manifestPath": manifest_path,
                "sha256": files[0]["sha256"], "bytes": len(data),
                "manifestDigest": manifest["manifestDigest"],
                "mergeBase": base.strip().lower() if ok else None,
                "ancestry": ancestry}
    finally:
        git_ok(checkout, "update-ref", "-d", src_ref)
        git_ok(checkout, "update-ref", "-d", tgt_ref)


def main(argv=None, transport=None) -> int:
    args = parse(argv)
    staged: list[Path] = []
    try:
        if args.flow_dir is not None:
            raise Stop("usage", code=2, detail=(
                "--flow-dir is retired; MR reads use the t-gitlab transport "
                "(GitLabClient over dp glab api)"))
        get = transport if transport is not None else load_transport()
        request = validated(Path(args.request), args.request_sha256)
        observed = read_mr(request, get)
        resolve(request, observed)
        exported = export(request, observed)
        staged = [exported["bundle"], exported["manifestPath"]]
        rechecked = read_mr(request, get)
        if rechecked["sourceSha"] != observed["sourceSha"] \
                or rechecked["targetSha"] != observed["targetSha"]:
            raise Stop("mr-moved", detail=(
                "MR moved between observation and export; "
                "re-read before any retry"))
        result = {"schema": EXPORT_SCHEMA, "token": request["token"],
                  "mrUrl": request["mrUrl"], "mrIid": request["mrIid"],
                  "status": "opened", "title": observed["title"],
                  "description": observed["description"],
                  "draft": bool(observed.get("draft")),
                  "sourceBranch": observed["sourceBranch"],
                  "targetBranch": observed["targetBranch"],
                  "sourceSha": observed["sourceSha"],
                  "targetSha": observed["targetSha"],
                  "mergeBase": exported["mergeBase"],
                  "ancestry": exported["ancestry"],
                  "bundleName": request["bundleName"],
                  "manifestName": request["manifestName"],
                  "sha256": exported["sha256"], "bytes": exported["bytes"],
                  "manifestDigest": exported["manifestDigest"],
                  "observedAt": now_iso()}
        if observed.get("fileLines"):
            result["fileLines"] = observed["fileLines"]
        if request.get("includeDiscussions"):
            discussions = read_discussions(request, get)
            result["discussions"] = discussions
            if request.get("discussions"):
                result["discussionsMode"] = str(request["discussions"])
            if not isinstance(observed.get("fileLines"), dict) \
                    or not observed.get("fileLines"):
                result["fileLines"] = anchored_file_lines(
                    Path(request["lenovoCheckout"]), observed["sourceSha"],
                    discussions)
    except Stop as stop:
        for path in staged:
            try:
                path.unlink()
            except OSError:
                pass
        print(json.dumps({"schema": EXPORT_SCHEMA, "outcome": "refused",
                          "reason": stop.reason, "detail": stop.detail},
                         ensure_ascii=False, separators=(",", ":")))
        print(f"mr export refused: {stop.reason}", file=sys.stderr)
        return stop.code
    except OSError as error:
        print(json.dumps({"schema": EXPORT_SCHEMA, "outcome": "refused",
                          "reason": "io-error",
                          "detail": str(error)[:DETAIL_MAX]},
                         ensure_ascii=False, separators=(",", ":")))
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    configure_stdio()
    raise SystemExit(main())
