#!/usr/bin/env python3
"""Dell side: refresh one mirrored MR (branches, metadata, discussions).

Reuses the verified signed-job import path: bind the sealed Lenovo export
job, verify the bundle/digests/manifest, fetch the exact revisions, move
the mirror refs by fast-forward only, reconcile the GitHub PR metadata and
draft state, then apply the deterministic discussion plan with a mapping
checkpoint after every GitHub write.  GitLab is read-only on Lenovo; this
driver never has a GitLab write surface.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dell_lan"))

from mirror_mr_common import (DETAIL_MAX, JOB_RE, RECEIPT_SCHEMA, Stop,
                              check_export_identity, load_mapping,
                              parse_mr_url, resolve_mirror)
from mirror_mr_utf8 import configure_stdio, guard_text
from mirror_mr_discussions import (load_map, plan_discussion_sync)
from mirror_mr_sync import sync_discussions
from mirror_mr_summary import build_summary
from dell_mirror_import import (fetch_into_mirror, load_github, verify_artifacts,
                                verify_mirror_job, verify_payload)
from dell_mirror_publish import push_refs, read_remote_refs, reconcile_refs
from mirror_mr_remote import verify_mirror_remote
from dell_lan_common import (default_bridge_dir, fetch_verified, load_bridge,
                             now_iso, read_key, write_json_atomic)

REFRESH_STATE_SCHEMA = "mirror-mr-refresh-state/1"

NEXT_ACTION = {
    "refreshed": "share the PR URL and refresh summary; no further action",
    "discussion-sync-partial": "re-run the same command; completed actions are checkpointed",
    "encoding-corrupted": "fix the source encoding upstream; nothing was mirrored",
    "source-ref-conflict": "resolve the conflicting source ref by hand, then retry",
    "target-not-fast-forward": "re-read the mirror target ref; a new request names current SHAs",
    "pr-conflict": "resolve the conflicting PR or ref by hand, then retry",
    "destination-not-private": "make the mirror private, or remap to a private mirror",
    "destination-unverified": "point the mirror clone origin and push URLs at the configured private mirror, then retry",
    "outcome-unknown": "re-run the same command: it resumes the same job id",
    "state-mismatch": "use the state file belonging to this MR and job id",
}


def parse(argv=None):
    parser = argparse.ArgumentParser(prog="dell_mirror_refresh.py", description=__doc__)
    parser.add_argument("--queue", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--key-format", default="raw", choices=("raw", "base64"))
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--shared", required=True)
    parser.add_argument("--mirror-dir", required=True)
    parser.add_argument("--mapping-file", required=True)
    parser.add_argument("--mr-url", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--discussion-map", default=None)
    parser.add_argument("--fetch-timeout", type=float, default=60.0)
    parser.add_argument("--poll", type=float, default=5.0)
    parser.add_argument("--provenance", default="fixture", choices=("fixture", "live"))
    parser.add_argument("--bridge-dir", type=Path, default=None)
    parser.add_argument("--github-dir", type=Path, default=None)
    return parser.parse_args(argv)


def blank_state(args) -> dict:
    return {"schema": REFRESH_STATE_SCHEMA, "mrUrl": args.mr_url,
            "mirrorRepo": None, "jobId": args.job_id, "token": None,
            "stage": "requested", "sourceSha": None, "targetSha": None,
            "sourceBranch": None, "targetBranch": None, "title": None,
            "description": None, "draft": False, "prUrl": None,
            "prNumber": None, "refsPushed": False, "baseUpdated": False,
            "headUpdated": False, "updatedAt": now_iso()}


def save_state(path: Path, state: dict) -> None:
    state["updatedAt"] = now_iso()
    write_json_atomic(path, state)


def pr_body(state: dict) -> str:
    return (f"Mirror of {state.get('mrUrl') or ''}\n\n"
            f"Source: {state['sourceBranch']}@{state['sourceSha']}\n"
            f"Target: {state['targetBranch']}@{state['targetSha']}\n\n"
            f"{state.get('description') or ''}").strip() + "\n"


def build_summary_from(result: dict | None, *, meta: dict, pr: dict,
                       state: dict, exported: dict, mode: str,
                       counts: dict, changed: bool,
                       partial_failure: str | None = None) -> dict:
    result = result or {}
    return build_summary(
        mr_iid=meta["iid"], mr_url=state["mrUrl"],
        pr_number=int(pr.get("number") or 0),
        pr_url=str(pr.get("url") or state.get("prUrl") or ""),
        base={"branch": state["targetBranch"], "sha": state["targetSha"],
              "updated": bool(state.get("baseUpdated"))},
        head={"branch": state["sourceBranch"], "sha": state["sourceSha"],
              "updated": bool(state.get("headUpdated"))},
        title=str(state.get("title") or ""),
        description=str(state.get("description") or ""),
        draft=bool(state.get("draft")),
        open_discussions=int(result.get("openDiscussions", 0)),
        open_notes=int(result.get("openNotes", 0)),
        outdated_copies=int(result.get("outdatedCopies", 0)),
        local_preserved=int(result.get("localPreserved", 0)),
        discussions_mode=mode, counts=counts, changed=changed,
        partial_failure=partial_failure)


def validate_map_pr(map_data: dict, pr_number: int | None) -> None:
    for raw_entity in (map_data or {}).get("entities", []):
        if not isinstance(raw_entity, dict):
            continue
        raw_pr = raw_entity.get("github_pr_number")
        try:
            entity_pr = int(raw_pr)
        except (TypeError, ValueError):
            entity_pr = None
        if pr_number is None or entity_pr != int(pr_number):
            target = ("no existing PR" if pr_number is None
                      else f"PR #{int(pr_number)}")
            raise Stop("discussion-map-pr-mismatch", detail=(
                f"discussion mapping targets GitHub PR #{raw_pr}, "
                f"refusing to apply to {target}"))


def validate_pr_identity(record: dict, mr_url: str, map_data: dict) -> None:
    number = int(record.get("number") or 0)
    state = str(record.get("state") or "open").lower()
    if state not in ("open", "opened"):
        raise Stop("pr-conflict",
                   detail=f"PR #{number} is {record.get('state')}")
    marker = f"Mirror of {mr_url}"
    lines = str(record.get("body") or "").splitlines()
    if not lines or lines[0] != marker:
        raise Stop("pr-conflict", detail=(
            f"PR #{number} body marker is not exactly {marker!r}"))
    validate_map_pr(map_data, number)


def find_existing_pr(github, repo: str, state: dict, head: str,
                     base: str) -> dict | None:
    pr_url = state.get("prUrl")
    if not pr_url:
        try:
            existing = github.find_open_pr(repo, head, base)
        except github.GithubError as error:
            raise Stop("pr-unreadable", detail=str(error)[:DETAIL_MAX])
        if existing is None:
            return None
        pr_url = existing["url"]
    try:
        return github.read_pr(pr_url)
    except github.GithubError as error:
        raise Stop("pr-unreadable", detail=str(error)[:DETAIL_MAX])


def sync_metadata(github, repo: str, state: dict, exported: dict,
                  map_data: dict | None = None) -> dict:
    head, base = state["sourceBranch"], state["targetBranch"]
    title = str(state.get("title") or "") or f"Mirror {state.get('mrUrl') or ''}"
    body = pr_body(state)
    draft = bool(exported.get("draft"))
    before = find_existing_pr(github, repo, state, head, base)
    pr_url = state.get("prUrl") or (before or {}).get("url")
    if before is not None:
        validate_pr_identity(before, state.get("mrUrl") or "",
                             map_data or {})
    else:
        validate_map_pr(map_data or {}, None)
        try:
            created = github.create_pr(repo, title, body, base, head,
                                       draft=draft)
        except github.GithubError as error:
            raise Stop("pr-write-unknown", verdict="unknown", code=3,
                       detail=str(error)[:DETAIL_MAX])
        pr_url = created["url"]
        state["prUrl"] = pr_url
    try:
        record = github.update_pr(
            repo, pr_url, title=title, body=body, base=base, head=head,
            draft=draft, head_oid=state["sourceSha"],
            base_oid=state["targetSha"])
    except github.GithubError as error:
        raise Stop("pr-write-unknown", verdict="unknown", code=3,
                   detail=str(error)[:DETAIL_MAX])
    changed = before is None
    if before is not None:
        changed = (str(before.get("title") or "") != title
                   or str(before.get("body") or "") != body
                   or bool(before.get("isDraft")) != draft
                   or str(before.get("baseRefName") or "") != base
                   or str(before.get("headRefOid") or "").lower()
                   != state["sourceSha"]
                   or str(before.get("baseRefOid") or "").lower()
                   != state["targetSha"])
    return {"url": pr_url, "number": int(record.get("number")
                                         or (before or {}).get("number") or 0),
            "metadataChanged": changed, "record": record}


def main(argv=None) -> int:
    args = parse(argv)
    if not JOB_RE.match(args.job_id or ""):
        print("dell mirror refresh usage: --job-id must be 32 lowercase hex",
              file=sys.stderr)
        return 2
    mirror = Path(args.mirror_dir)
    state_path = Path(args.state)
    receipt_path = Path(args.receipt)
    map_path = Path(args.discussion_map) if args.discussion_map \
        else state_path.parent / f"{state_path.stem}.discussions.json"
    if not all(path.is_absolute()
               for path in (mirror, state_path, receipt_path, map_path)):
        print("dell mirror refresh usage: paths must be absolute", file=sys.stderr)
        return 2
    for path in (state_path, receipt_path, map_path):
        if path == mirror or mirror in path.parents:
            print("dell mirror refresh usage: state/receipt/discussion-map "
                  "must stay outside the mirror", file=sys.stderr)
            return 2
    receipt: dict = {"schema": RECEIPT_SCHEMA, "route": "refresh",
                     "provenance": args.provenance, "verdict": None,
                     "reason": None, "detail": "", "mrUrl": args.mr_url,
                     "mirrorRepo": None, "prUrl": None, "prNumber": None,
                     "sourceSha": None, "targetSha": None,
                     "discussionMap": str(map_path), "summary": None,
                     "table": None, "checkedAt": now_iso()}
    state = blank_state(args)
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            receipt.update(verdict="refused", reason="state-malformed",
                           detail=str(error)[:DETAIL_MAX])
            return finish(receipt, receipt_path, 1)
        if not isinstance(loaded, dict) \
                or loaded.get("schema") != REFRESH_STATE_SCHEMA \
                or loaded.get("jobId") != args.job_id \
                or loaded.get("mrUrl") != args.mr_url:
            receipt.update(verdict="refused", reason="state-mismatch",
                           detail="state names another job or MR")
            return finish(receipt, receipt_path, 1)
        state = loaded
    code = 0
    meta = None
    pr = None
    summary_context = None
    try:
        meta = parse_mr_url(args.mr_url)
        mapping = load_mapping(Path(args.mapping_file))
        mirror_repo = resolve_mirror(mapping, meta["host"], meta["project"])
        receipt["mirrorRepo"] = mirror_repo
        state["mirrorRepo"] = mirror_repo
        map_data = load_map(map_path)
        if not mirror.is_dir():
            raise Stop("mirror-unavailable", detail=f"no mirror checkout: {mirror}")
        github = load_github(args.github_dir)
        bridge = load_bridge(args.bridge_dir or default_bridge_dir())
        queue = Path(args.queue)
        key = read_key(bridge, queue, Path(args.key_file), args.key_format,
                       repos=[mirror], shared=Path(args.shared))
        job = verify_mirror_job(bridge, queue, key, args.job_id)
        payload = fetch_verified(bridge, queue, key, args.job_id,
                                 args.fetch_timeout, args.poll)
        exported = verify_payload(payload, job)
        try:
            guard_text(exported, "Lenovo export")
        except ValueError as error:
            raise Stop("encoding-corrupted", detail=str(error)[:DETAIL_MAX])
        check_export_identity(exported, args.mr_url, meta["iid"])
        if state.get("sourceSha") not in (None, exported["sourceSha"].lower()) \
                or state.get("targetSha") not in (None, exported["targetSha"].lower()):
            raise Stop("state-mismatch", detail="sealed SHAs moved under one job id")
        existing_pr = find_existing_pr(
            github, mirror_repo, state, exported["sourceBranch"],
            exported["targetBranch"])
        if existing_pr is None:
            validate_map_pr(map_data, None)
        else:
            validate_pr_identity(existing_pr, args.mr_url, map_data)
        state.update({"token": exported.get("token"),
                      "sourceSha": exported["sourceSha"].lower(),
                      "targetSha": exported["targetSha"].lower(),
                      "sourceBranch": exported["sourceBranch"],
                      "targetBranch": exported["targetBranch"],
                      "title": exported.get("title") or "",
                      "description": exported.get("description") or "",
                      "draft": bool(exported.get("draft"))})
        state["stage"] = "fetched"
        save_state(state_path, state)
        bundle = verify_artifacts(exported, args, payload)
        fetch_into_mirror(mirror, bundle, exported)
        state["stage"] = "verified"
        save_state(state_path, state)
        if exported.get("ancestry") == "disjoint":
            raise Stop("evidence-gap", verdict="mismatch", detail=(
                "source and target share no merge-base; the change cannot be "
                "proven equivalent"))
        if github.repo_visibility(mirror_repo) != "private":
            raise Stop("destination-not-private",
                       detail=f"{mirror_repo} is not private")
        fixture_remote = args.github_dir is not None
        verify_mirror_remote(mirror, mirror_repo,
                             allow_local_fixture=fixture_remote)
        branches = {state["sourceBranch"], state["targetBranch"]}
        if not state.get("refsPushed"):
            moved = reconcile_refs(mirror, state, allow_source_ff=True)
            push_refs(mirror, state, mirror_repo=mirror_repo,
                      allow_local_fixture=fixture_remote)
            state["baseUpdated"] = bool(moved.get("target", {}).get("updated"))
            state["headUpdated"] = bool(moved.get("source", {}).get("updated"))
            state["refsPushed"] = True
            state["stage"] = "refs-published"
            save_state(state_path, state)
        else:
            observed = read_remote_refs(
                mirror, branches, mirror_repo=mirror_repo,
                allow_local_fixture=fixture_remote)
            stale = any(observed.get(branch) != state[key_name]
                        for branch, key_name in (
                            (state["targetBranch"], "targetSha"),
                            (state["sourceBranch"], "sourceSha")))
            if stale:
                moved = reconcile_refs(mirror, state, allow_source_ff=True)
                push_refs(mirror, state, mirror_repo=mirror_repo,
                          allow_local_fixture=fixture_remote)
                state["baseUpdated"] = bool(
                    moved.get("target", {}).get("updated"))
                state["headUpdated"] = bool(
                    moved.get("source", {}).get("updated"))
                save_state(state_path, state)
        if github.repo_visibility(mirror_repo) != "private":
            raise Stop("destination-not-private",
                       detail=f"{mirror_repo} is not private")
        pr = sync_metadata(github, mirror_repo, state, exported, map_data)
        receipt.update({"prUrl": pr["url"], "prNumber": pr["number"],
                        "sourceSha": state["sourceSha"],
                        "targetSha": state["targetSha"]})
        state.update({"prUrl": pr["url"], "prNumber": pr["number"],
                      "stage": "pr-updated"})
        save_state(state_path, state)
        discussions_present = "discussions" in exported
        raw_mode = str(exported.get("discussionsMode") or "open")
        mode = "review" if raw_mode == "review" else "open-only"
        counts = {name: 0 for name in ("create", "add_reply", "update",
                                       "delete", "hide", "restore", "noop")}
        changed = bool(pr["metadataChanged"] or state.get("baseUpdated")
                       or state.get("headUpdated"))
        sync_result = {}
        if discussions_present:
            discussions = exported.get("discussions")
            if not isinstance(discussions, list):
                raise Stop("export-malformed",
                           detail="discussions is not an array")
            plan = plan_discussion_sync(
                map_data, mr_iid=meta["iid"], pr_number=pr["number"],
                source_revision=state["sourceSha"], discussions=discussions,
                file_lines=exported.get("fileLines"), mode=mode)
            counts = dict(plan["counts"])
            summary_context = (plan, mode)
            sync_result = sync_discussions(
                github, mirror_repo, pr["number"], map_data, map_path, plan,
                source_revision=state["sourceSha"])
            counts = dict(sync_result["counts"])
        summary = build_summary_from(
            sync_result, meta=meta, pr=pr, state=state, exported=exported,
            mode=mode, counts=counts,
            changed=bool(changed or any(counts.get(name)
                                        for name in ("create", "add_reply",
                                                     "update", "delete",
                                                     "hide", "restore"))))
        receipt["summary"] = summary
        receipt["table"] = summary["table"]
        state["stage"] = "refreshed"
        save_state(state_path, state)
        receipt["verdict"] = "refreshed"
        receipt["reason"] = "refreshed"
    except Stop as stop:
        if stop.verdict == "unknown":
            try:
                save_state(state_path, state)
            except OSError:
                pass
        if meta is not None and pr is not None:
            counts = {}
            mode = "open-only"
            if summary_context:
                plan, mode = summary_context
                counts = dict(plan.get("counts") or {})
            try:
                summary = build_summary_from(
                    {}, meta=meta, pr=pr, state=state,
                    exported=exported if "exported" in locals() else {},
                    mode=mode, counts=counts,
                    changed=bool(state.get("baseUpdated")
                                 or state.get("headUpdated")),
                    partial_failure=stop.reason)
                receipt["summary"] = summary
                receipt["table"] = summary["table"]
            except Exception:
                pass
            receipt.update({"prUrl": pr["url"], "prNumber": pr["number"]})
        receipt["verdict"] = stop.verdict
        receipt["reason"] = stop.reason
        receipt["detail"] = stop.detail
        code = stop.code
    except OSError as error:
        receipt["verdict"] = "mismatch"
        receipt["reason"] = "io-error"
        receipt["detail"] = str(error)[:DETAIL_MAX]
        code = 1
    receipt["nextAction"] = NEXT_ACTION.get(
        receipt["reason"], "stop and reconcile before any retry")
    if state.get("prUrl"):
        receipt["prUrl"] = state["prUrl"]
        receipt["prNumber"] = state.get("prNumber")
    return finish(receipt, receipt_path, code)


def finish(receipt: dict, receipt_path: Path, code: int) -> int:
    text = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=f".{receipt_path.name}.", suffix=".tmp",
            dir=str(receipt_path.parent))
        os.close(handle)
        try:
            Path(temp_name).write_bytes(text.encode("utf-8"))
            os.replace(temp_name, receipt_path)
        finally:
            if Path(temp_name).exists():
                Path(temp_name).unlink()
    except OSError as error:
        print(text, end="")
        print(f"dell mirror refresh receipt unwritable: {error}", file=sys.stderr)
        return 3
    print(text, end="")
    if receipt.get("table"):
        print(str(receipt["table"]), file=sys.stderr)
    print(f"dell mirror refresh {receipt['verdict']} : {receipt['reason']}",
          file=sys.stderr)
    return code


if __name__ == "__main__":
    configure_stdio()
    raise SystemExit(main())
