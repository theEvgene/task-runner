"""Lenovo-side provider for scheduled automatic MR rebase, resolution, and merge.

Wraps the existing GitLabClient and guarded operations. Reads are paginated and
fail closed; every mutation re-runs a fresh preflight, checks snapshot drift and
thread digests, then verifies readback. Resolution is a separate explicit
``resolve_discussions`` opt-in and leaves the existing guarded refusal intact.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, unquote

from .core_ci_wait import latest_pipeline_for_sha, pipeline_status_kind
from .core_merge import MERGEABLE_STATES, _native_status, merge_mr
from .core_rebase import _fetch_branch_sha, _is_ancestor, rebase_mr
from .core_write import resolve_discussion
from .devplatform import read_approvals
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_UNKNOWN_MUTATION,
    SHA_RE,
    TGitlabError,
    parse_mr_url,
)
from .overview_readiness import parse_approvers
from .remediation_guard import discussion_digest

DEFAULT_HOST = "gitlab.tcsbank.ru"
MAX_THREADS = 1000
MAX_NOTES = 10000
_CONFLICT_STATES = {"conflict", "cannot_be_merged", "cannot_be_merged_recheck"}


def _error(code: str, message: str, *, exit_code: int = EXIT_BLOCKED, **details: Any) -> TGitlabError:
    return TGitlabError(code, message, exit_code=exit_code, details=dict(details))


def user_id(host: str, client: GitLabClient | None = None) -> int:
    """Verify and return the active Lenovo GitLab user id for the given host."""
    cli = client if client is not None else GitLabClient()
    user = cli.get(host, "/user")
    if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
        raise _error("gitlab_user_unconfirmed", "Could not verify active Lenovo GitLab user")
    return user["id"]


class Provider:
    """Auto-merge provider over the existing Lenovo t_gitlab operations."""

    def __init__(self, client: GitLabClient | None = None) -> None:
        self.client = client if client is not None else GitLabClient()
        self._last_host: str | None = None

    def user_id(self, host: str | None = None) -> int:
        target = host or self._last_host or DEFAULT_HOST
        if not isinstance(target, str) or not target.strip():
            raise _error("invalid_host", "A GitLab host is required to verify the active user")
        return user_id(target.strip().lower(), self.client)

    @staticmethod
    def _config(config: Any) -> dict[str, Any]:
        if not isinstance(config, dict):
            raise _error("auto_config_invalid", "Auto-merge configuration is unavailable")
        host = config.get("host")
        project = config.get("project")
        target = config.get("target_branch")
        uid = config.get("user_id")
        if not isinstance(host, str) or not host.strip():
            raise _error("auto_config_invalid", "Auto-merge host is missing")
        if not isinstance(project, str) or not unquote(project).strip("/"):
            raise _error("auto_config_invalid", "Auto-merge project is missing")
        if not isinstance(target, str) or not target.strip():
            raise _error("auto_config_invalid", "Auto-merge target_branch is missing")
        if type(uid) is not int or uid <= 0:
            raise _error("auto_config_invalid", "Pinned GitLab user_id is missing")
        return {
            "host": host.strip().lower(),
            "project": unquote(project).strip("/"),
            "target_branch": target.strip(),
            "user_id": uid,
        }

    def _active_user(self, host: str, expected_id: int) -> dict[str, Any]:
        user = self.client.get(host, "/user")
        if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
            raise _error("gitlab_user_unconfirmed", "Could not verify active Lenovo GitLab user")
        if user["id"] != expected_id:
            raise _error(
                "auto_user_mismatch",
                f"Active GitLab user {user['id']} does not match pinned user_id {expected_id}",
                expected_user_id=expected_id,
                observed_user_id=user["id"],
            )
        name = user.get("username")
        return {"id": user["id"], "username": name.strip() if isinstance(name, str) and name.strip() else None}

    def discover(self, config: dict[str, Any]) -> list[str]:
        """Paginated list of own opened MR URLs (including Draft) for the target branch."""
        cfg = self._config(config)
        host, project, uid = cfg["host"], cfg["project"], cfg["user_id"]
        self._last_host = host
        self._active_user(host, uid)
        encoded = quote(project, safe="")
        path = f"/projects/{encoded}/merge_requests?state=opened&scope=all&author_id={uid}"
        paged = self.client.paginate(host, path)
        if not isinstance(paged, dict):
            raise _error("discovery_incomplete", "MR discovery returned no pagination envelope", exit_code=EXIT_INCOMPLETE)
        completeness = paged.get("completeness")
        if not isinstance(completeness, dict) or completeness.get("comprehensive") is not True:
            raise _error(
                "discovery_incomplete",
                "MR discovery pagination was incomplete",
                exit_code=EXIT_INCOMPLETE,
                completeness=completeness if isinstance(completeness, dict) else None,
            )
        items = paged.get("items")
        if not isinstance(items, list):
            raise _error("discovery_incomplete", "MR discovery items are unreadable", exit_code=EXIT_INCOMPLETE)
        urls: list[str] = []
        seen: set[str] = set()
        for row in items:
            author = row.get("author") if isinstance(row, dict) else None
            if not isinstance(author, dict) or type(author.get("id")) is not int:
                raise _error("discovery_incomplete", "Discovered MR author identity is unreadable", exit_code=EXIT_INCOMPLETE)
            state = row.get("state")
            target = row.get("target_branch")
            web_url = row.get("web_url")
            if not isinstance(state, str) or not isinstance(target, str) or not isinstance(web_url, str) or not web_url.strip():
                raise _error("discovery_incomplete", "Discovered MR metadata is incomplete", exit_code=EXIT_INCOMPLETE)
            if state != "opened" or author["id"] != uid or target != cfg["target_branch"]:
                continue
            try:
                ident = parse_mr_url(web_url)
            except TGitlabError as exc:
                raise _error("discovery_incomplete", "Discovered MR URL is invalid", exit_code=EXIT_INCOMPLETE) from exc
            if ident["host"] != host or ident["project"] != project:
                raise _error("discovery_incomplete", "Discovered MR is outside the configured host/project", exit_code=EXIT_INCOMPLETE)
            if ident["url"] not in seen:
                seen.add(ident["url"])
                urls.append(ident["url"])
        return urls

    def _read_mr(self, host: str, project: str, iid: int) -> dict[str, Any]:
        mr = self.client.get(host, f"/projects/{project}/merge_requests/{iid}")
        raw = mr.get("sha") if isinstance(mr, dict) else None
        if not isinstance(raw, str) or not SHA_RE.fullmatch(raw.lower()):
            raise _error("mr_unavailable", f"MR !{iid} metadata or head SHA unavailable")
        return mr

    def _read_threads(self, host: str, project: str, iid: int) -> tuple[dict[str, str], set[str]]:
        """Disk-free bounded digests of all resolvable threads plus unresolved ids."""
        paged = self.client.paginate(host, f"/projects/{project}/merge_requests/{iid}/discussions")
        if not isinstance(paged, dict):
            raise _error("threads_incomplete", "Discussions pagination returned no envelope", exit_code=EXIT_INCOMPLETE)
        completeness = paged.get("completeness")
        if not isinstance(completeness, dict) or completeness.get("comprehensive") is not True:
            raise _error("threads_incomplete", "Discussions pagination was incomplete", exit_code=EXIT_INCOMPLETE)
        items = paged.get("items")
        if not isinstance(items, list) or len(items) > MAX_THREADS:
            raise _error("threads_incomplete", "Discussions pagination is malformed or exceeds bounds", exit_code=EXIT_INCOMPLETE)
        threads: dict[str, str] = {}
        unresolved: set[str] = set()
        total_notes = 0
        for disc in items:
            if not isinstance(disc, dict) or not isinstance(disc.get("id"), str) or not disc["id"].strip():
                raise _error("discussion_unreadable", "Discussion identity is unavailable")
            notes = disc.get("notes")
            if not isinstance(notes, list) or not notes:
                raise _error("discussion_unreadable", "Discussion notes are unavailable")
            total_notes += len(notes)
            if total_notes > MAX_NOTES:
                raise _error("threads_incomplete", "Discussions exceed the bounded note limit", exit_code=EXIT_INCOMPLETE)
            resolvable = []
            for note in notes:
                if not isinstance(note, dict):
                    raise _error("discussion_unreadable", "Discussion note is unreadable")
                if "resolvable" in note and type(note["resolvable"]) is not bool:
                    raise _error("discussion_unreadable", "Discussion note resolvability is invalid")
                if note.get("resolvable") is True:
                    resolvable.append(note)
            if not resolvable:
                continue
            if disc["id"] in threads:
                raise _error("discussion_unreadable", "Duplicate discussion identity")
            digest = discussion_digest(disc)
            threads[disc["id"]] = digest
            for note in resolvable:
                if type(note.get("resolved")) is not bool:
                    raise _error("discussion_state_unreadable", "Discussion resolved state is incomplete")
                if note["resolved"] is False:
                    unresolved.add(disc["id"])
        return threads, unresolved

    def _approved(
        self,
        host: str,
        project: str,
        iid: int,
        sha: str,
        mr: dict[str, Any],
        active: dict[str, Any],
        own: bool,
    ) -> bool:
        if not own:
            return False
        try:
            approvals = read_approvals(self.client, host, project, iid, sha)
            names, valid = parse_approvers(approvals)
            if not isinstance(approvals, dict) or not valid or not names:
                return False
            if "approvals_left" in approvals:
                left = approvals["approvals_left"]
                if type(left) is not int or left != 0:
                    return False
            rules_raw = self.client.get(host, f"/projects/{project}/merge_requests/{iid}/approval_state")
            rules = rules_raw.get("rules") if isinstance(rules_raw, dict) else None
            if not isinstance(rules, list):
                return False
            for rule in rules:
                if (
                    not isinstance(rule, dict)
                    or not isinstance(rule.get("name"), str)
                    or type(rule.get("approvals_required")) is not int
                    or rule["approvals_required"] < 0
                    or type(rule.get("approved")) is not bool
                ):
                    return False
                if rule["approvals_required"] > 0 and rule["approved"] is not True:
                    return False
            author = mr.get("author") if isinstance(mr.get("author"), dict) else {}
            author_name = author.get("username") if isinstance(author.get("username"), str) else None
            active_name = active.get("username")
            excluded = {name for name in (author_name, active_name) if isinstance(name, str) and name}
            return any(name not in excluded for name in names)
        except Exception:
            return False

    def _ci_passed(self, host: str, project: str, iid: int, sha: str) -> bool:
        try:
            pipeline, completeness = latest_pipeline_for_sha(self.client, host, project, iid, sha)
            if not isinstance(completeness, dict) or completeness.get("comprehensive") is not True:
                return False
            if not isinstance(pipeline, dict) or type(pipeline.get("id")) is not int:
                return False
            pid = pipeline["id"]
            detail = self.client.get(host, f"/projects/{project}/pipelines/{pid}")
            if not isinstance(detail, dict) or detail.get("id") != pid:
                return False
            if str(detail.get("sha") or "").lower() != sha:
                return False
            return pipeline_status_kind(detail.get("status")) == "passed"
        except Exception:
            return False

    def _need_rebase(self, host: str, project: str, target: str, sha: str, native: str) -> bool:
        if not target:
            return False
        try:
            tip = _fetch_branch_sha(self.client, host, project, target, required=True)
            if not tip or tip.lower() == sha:
                return False
            return not _is_ancestor(self.client, host, project, tip, sha)
        except Exception:
            return native == "need_rebase"

    def inspect(self, url: str, config: dict[str, Any]) -> dict[str, Any]:
        cfg = self._config(config)
        ident = parse_mr_url(url)
        host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
        self._last_host = host
        active = self._active_user(host, cfg["user_id"])
        mr = self._read_mr(host, project, iid)
        sha = str(mr["sha"]).lower()
        state = mr.get("state")
        target = mr.get("target_branch") if isinstance(mr.get("target_branch"), str) else ""
        native = _native_status(mr)
        author = mr.get("author") if isinstance(mr.get("author"), dict) else {}
        author_id = author.get("id")
        author_name = author.get("username") if isinstance(author.get("username"), str) else None
        active_name = active.get("username")
        own = (
            type(author_id) is int
            and author_id == cfg["user_id"]
            and (not author_name or not active_name or author_name == active_name)
        )
        scope_ok = host == cfg["host"] and unquote(ident["project"]).strip("/") == cfg["project"]
        allowed = target == cfg["target_branch"]
        title = str(mr.get("title") or "").lstrip().lower()
        ready = not (mr.get("draft") is True or mr.get("work_in_progress") is True or title.startswith(("draft:", "wip:")))
        has_conflicts = mr.get("has_conflicts")
        conflict = has_conflicts is True or native in _CONFLICT_STATES
        known_conflict_state = isinstance(has_conflicts, bool) or native in MERGEABLE_STATES or native == "need_rebase"
        no_conflict = not conflict and known_conflict_state
        eligible = bool(scope_ok and own and state == "opened" and ready and allowed and no_conflict)
        threads, _ = self._read_threads(host, project, iid)
        approved = self._approved(host, project, iid, sha, mr, active, own)
        ci_passed = self._ci_passed(host, project, iid, sha)
        need_rebase = self._need_rebase(host, project, target, sha, native) if allowed else False
        mergeable = bool(state == "opened" and native in MERGEABLE_STATES and not conflict and not bool(has_conflicts))
        merged = state == "merged"
        try:
            after = self.client.get(host, f"/projects/{project}/merge_requests/{iid}")
            after_sha = str(after.get("sha") or "").lower() if isinstance(after, dict) else ""
            after_state = after.get("state") if isinstance(after, dict) else None
            after_target = after.get("target_branch") if isinstance(after, dict) and isinstance(after.get("target_branch"), str) else target
        except TGitlabError:
            after_sha, after_state, after_target = "", None, target
        if not SHA_RE.fullmatch(after_sha) or after_sha != sha or after_state != state or after_target != target:
            return {
                "sha": after_sha if SHA_RE.fullmatch(after_sha) else sha,
                "target_branch": after_target,
                "eligible": False,
                "approved": False,
                "threads": {},
                "need_rebase": False,
                "ci_passed": False,
                "mergeable": False,
                "merged": after_state == "merged",
            }
        return {
            "sha": sha,
            "target_branch": target,
            "eligible": eligible,
            "approved": approved,
            "threads": threads,
            "need_rebase": need_rebase,
            "ci_passed": ci_passed,
            "mergeable": mergeable,
            "merged": merged,
        }

    def _preflight(
        self,
        fresh: dict[str, Any],
        snapshot: Any,
        cfg: dict[str, Any],
        action: str,
    ) -> None:
        if not isinstance(snapshot, dict):
            raise _error("auto_snapshot_invalid", "Snapshot is required before mutation", mutation_attempted=False)
        expected_sha = snapshot.get("sha")
        if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha.lower()):
            raise _error("auto_snapshot_invalid", "Snapshot SHA is invalid", mutation_attempted=False)
        if str(fresh.get("sha") or "").lower() != expected_sha.lower():
            raise _error(
                "auto_head_drift",
                "MR head SHA changed before mutation",
                mutation_attempted=False,
                expected_sha=expected_sha,
                observed_sha=fresh.get("sha"),
            )
        if fresh.get("target_branch") != cfg["target_branch"]:
            raise _error(
                "auto_target_drift",
                "MR target branch does not match the configured target",
                mutation_attempted=False,
                expected_target=cfg["target_branch"],
                observed_target=fresh.get("target_branch"),
            )
        if snapshot.get("target_branch") is not None and snapshot.get("target_branch") != fresh.get("target_branch"):
            raise _error("auto_target_drift", "MR target branch changed since snapshot", mutation_attempted=False)
        snap_threads = snapshot.get("threads")
        if not isinstance(snap_threads, dict) or fresh.get("threads") != snap_threads:
            raise _error("auto_threads_changed", "Resolvable discussion threads changed before mutation", mutation_attempted=False)
        if action == "merge" and fresh.get("merged") is True:
            return
        if fresh.get("eligible") is not True:
            raise _error("auto_not_eligible", "MR is not eligible for automated mutation", mutation_attempted=False)
        if action == "rebase" and (snapshot.get("need_rebase") is False or fresh.get("need_rebase") is not True):
            raise _error("auto_rebase_not_needed", "MR no longer needs an automated rebase", mutation_attempted=False)

    def _discussion_notes(self, disc: Any, discussion_id: str, expected_digest: str) -> tuple[list[dict[str, Any]], bool]:
        if not isinstance(disc, dict) or disc.get("id") != discussion_id:
            raise _error("auto_thread_changed", "Discussion identity changed", mutation_attempted=False, discussion_id=discussion_id)
        try:
            digest = discussion_digest(disc)
        except TGitlabError as exc:
            raise _error(
                "auto_thread_changed",
                "Discussion content is unreadable or changed",
                mutation_attempted=False,
                discussion_id=discussion_id,
            ) from exc
        if digest != expected_digest:
            raise _error("auto_thread_changed", "Discussion content changed before mutation", mutation_attempted=False, discussion_id=discussion_id)
        notes = [n for n in disc.get("notes") or [] if isinstance(n, dict) and n.get("resolvable") is True]
        if not notes or any(type(n.get("resolved")) is not bool for n in notes):
            raise _error("auto_thread_changed", "Discussion resolvable state is incomplete", mutation_attempted=False, discussion_id=discussion_id)
        return notes, any(n["resolved"] is False for n in notes)

    def _verify_mr_readback(self, host: str, project: str, iid: int, sha: str, cfg: dict[str, Any]) -> None:
        mr = self.client.get(host, f"/projects/{project}/merge_requests/{iid}")
        if (
            not isinstance(mr, dict)
            or mr.get("state") != "opened"
            or str(mr.get("sha") or "").lower() != sha
            or str(mr.get("target_branch") or "") != cfg["target_branch"]
        ):
            raise _error(
                "auto_readback_unverified",
                "MR readback did not match the verified head and target",
                exit_code=EXIT_UNKNOWN_MUTATION,
                mutation_attempted=True,
            )

    def perform(
        self,
        action: str,
        url: str,
        config: dict[str, Any],
        snapshot: dict[str, Any],
        discussion_id: str | None = None,
    ) -> bool:
        cfg = self._config(config)
        raw = config if isinstance(config, dict) else {}
        if raw.get("observe_only") is True:
            raise _error("auto_observe_only", "observe_only mode forbids mutations", mutation_attempted=False)
        if raw.get("enabled") is False:
            raise _error("auto_disabled", "Auto-merge is disabled", mutation_attempted=False)
        if action not in ("rebase", "resolve", "merge"):
            raise _error("auto_action_invalid", f"Unsupported auto action: {action!r}", mutation_attempted=False)
        if action == "resolve" and raw.get("resolve_discussions") is not True:
            raise _error(
                "auto_resolve_not_enabled",
                "Discussion resolution requires explicit resolve_discussions opt-in",
                mutation_attempted=False,
            )
        ident = parse_mr_url(url)
        if ident["host"] != cfg["host"] or ident["project"] != cfg["project"]:
            raise _error("auto_scope_violation", "MR URL is outside the configured host/project", mutation_attempted=False)
        host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
        fresh = self.inspect(url, cfg)
        self._preflight(fresh, snapshot, cfg, action)

        if action == "rebase":
            result, code = rebase_mr(self.client, mr_url=url, expected_sha=fresh["sha"])
            if code != 0 or not isinstance(result, dict) or result.get("ok") is not True or result.get("verified") is not True:
                raise _error("auto_rebase_unverified", "Rebase was not verified", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
            observed = result.get("observed_source_sha")
            if not isinstance(observed, str) or not SHA_RE.fullmatch(observed.lower()):
                raise _error("auto_rebase_unverified", "Rebase result lacks a verified source SHA", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
            if result.get("rebased") is True and observed.lower() == fresh["sha"]:
                raise _error("auto_rebase_unverified", "Rebase reported no source head change", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
            after = self.client.get(host, f"/projects/{project}/merge_requests/{iid}")
            if (
                not isinstance(after, dict)
                or after.get("state") != "opened"
                or str(after.get("target_branch") or "") != cfg["target_branch"]
                or str(after.get("sha") or "").lower() != observed.lower()
                or bool(after.get("has_conflicts"))
                or after.get("merge_error")
                or after.get("rebase_in_progress") is True
            ):
                raise _error("auto_rebase_unverified", "Rebase readback did not verify MR state", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
            return True

        if action == "resolve":
            if not isinstance(discussion_id, str) or not discussion_id.strip() or "/" in discussion_id or "?" in discussion_id:
                raise _error("invalid_discussion_id", "A valid discussion_id is required", mutation_attempted=False)
            discussion_id = discussion_id.strip()
            snap_threads = snapshot["threads"]
            if discussion_id not in fresh["threads"] or fresh["threads"].get(discussion_id) != snap_threads.get(discussion_id):
                raise _error(
                    "auto_thread_changed",
                    "Selected discussion is not in the verified snapshot",
                    mutation_attempted=False,
                    discussion_id=discussion_id,
                )
            expected_digest = fresh["threads"][discussion_id]
            disc_path = f"/projects/{project}/merge_requests/{iid}/discussions/{discussion_id}"
            pre_disc = self.client.get(host, disc_path)
            _, unresolved = self._discussion_notes(pre_disc, discussion_id, expected_digest)
            if unresolved:
                result, code = resolve_discussion(
                    self.client,
                    mr_url=url,
                    discussion_id=discussion_id,
                    resolved=True,
                    plan_only=False,
                    require_approval=False,
                )
                if code != 0 or not isinstance(result, dict) or result.get("ok") is not True or result.get("verified") is not True:
                    raise _error("auto_resolve_unverified", "Discussion resolution was not verified", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
            after_disc = self.client.get(host, disc_path)
            _, still_unresolved = self._discussion_notes(after_disc, discussion_id, expected_digest)
            if still_unresolved:
                raise _error("auto_resolve_unverified", "Discussion remains unresolved after readback", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=unresolved)
            self._verify_mr_readback(host, project, iid, fresh["sha"], cfg)
            return True

        if fresh.get("merged") is True:
            return True
        missing = [key for key in ("eligible", "approved", "ci_passed", "mergeable") if fresh.get(key) is not True]
        if missing:
            raise _error("auto_not_ready", "MR is not ready for automated merge", mutation_attempted=False, failed=missing)
        threads_now, unresolved_now = self._read_threads(host, project, iid)
        if threads_now != fresh["threads"]:
            raise _error("auto_threads_changed", "Resolvable discussion threads changed before merge", mutation_attempted=False)
        if unresolved_now:
            raise _error(
                "auto_threads_unresolved",
                "Unresolved resolvable discussions remain before merge",
                mutation_attempted=False,
                discussions=sorted(unresolved_now),
            )
        result, code = merge_mr(
            self.client,
            mr_url=url,
            expected_sha=fresh["sha"],
            squash=True,
            remove_source_branch=False,
        )
        if code != 0 or not isinstance(result, dict) or result.get("ok") is not True or result.get("verified") is not True:
            raise _error("auto_merge_unverified", "Merge was not verified", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
        after = self.client.get(host, f"/projects/{project}/merge_requests/{iid}")
        if not isinstance(after, dict) or after.get("state") != "merged" or str(after.get("sha") or "").lower() != fresh["sha"]:
            raise _error("auto_merge_unverified", "Merge readback did not confirm the merged state", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
        return True
