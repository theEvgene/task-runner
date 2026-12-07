"""Narrow GitHub adapter: inspect a merged PR and create, never rewrite, its ref."""

from __future__ import annotations

import json
import re
from urllib.parse import quote

from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_UNKNOWN, TGitError


class GitHubSource:
    def __init__(self, identity: dict, runner):
        self.identity = identity
        self.runner = runner
        self.prefix = "repos/" + quote(identity["repo"], safe="/")

    def request(self, method: str, endpoint: str, fields: dict | None = None):
        argv = ["gh", "api", "--hostname", self.identity["host"],
                "--include", "--method", method, endpoint,
                "--header", "Accept: application/vnd.github+json"]
        for key, value in (fields or {}).items():
            argv += ["--raw-field", f"{key}={value}"]
        try:
            code, out, _ = self.runner(argv)
            headers, body = out.replace("\r\n", "\n").split("\n\n", 1)
            match = re.fullmatch(r"HTTP/\S+ (\d{3})(?: .*)?", headers.splitlines()[0])
            status = int(match[1]) if match else 0
            data = json.loads(body)
        except Exception as error:
            raise TGitError("github_response_unknown", "No usable GitHub HTTP response",
                            exit_code=EXIT_UNKNOWN) from error
        if (type(code) is not int or not isinstance(data, dict) or not 100 <= status <= 599
                or (200 <= status < 300 and code != 0)):
            raise TGitError("github_response_unknown", "GitHub response is incomplete",
                            exit_code=EXIT_UNKNOWN)
        return status, data

    def merged_pr(self, branch: str, expected_sha: str) -> dict:
        status, data = self.request("GET", f"{self.prefix}/pulls/{self.identity['number']}")
        if status != 200:
            raise TGitError("github_pr_unavailable", "Cannot verify the original PR",
                            exit_code=EXIT_UNKNOWN, details={"http_status": status})
        head, base = data.get("head"), data.get("base")
        if not isinstance(head, dict) or not isinstance(base, dict):
            raise TGitError("github_response_unknown", "PR source or base is malformed",
                            exit_code=EXIT_UNKNOWN)
        if (data.get("html_url") != self.identity["url"]
                or data.get("number") != self.identity["number"]
                or data.get("merged") is not True or data.get("state") != "closed"):
            raise TGitError("github_pr_not_merged", "Expected the exact merged GitHub PR",
                            exit_code=EXIT_BLOCKED)
        wanted = self.identity["repo"].lower()
        for side in (head, base):
            repo = side.get("repo")
            if not isinstance(repo, dict):
                raise TGitError("github_response_unknown", "PR repository identity is unavailable",
                                exit_code=EXIT_UNKNOWN)
            if (str(repo.get("full_name", "")).lower() != wanted
                    or repo.get("private") is not True
                    or str(repo.get("html_url", "")).lower()
                    != f"https://{self.identity['host']}/{wanted}"):
                raise TGitError("github_source_repo_mismatch",
                                "Source must belong to the same configured private mirror; forks need a separate route",
                                exit_code=EXIT_BLOCKED)
        if (head.get("sha") != expected_sha or head.get("ref") != branch
                or base.get("ref") == branch):
            raise TGitError("github_source_changed", "Original PR source identity differs",
                            exit_code=EXIT_CONFLICT,
                            details={"expected_sha": expected_sha,
                                     "observed_sha": head.get("sha"),
                                     "expected_branch": branch,
                                     "observed_branch": head.get("ref")})
        return {"original_head_sha": expected_sha, "source_branch": branch,
                "merged": True}

    def ref_sha(self, branch: str) -> str | None:
        status, data = self.request("GET", f"{self.prefix}/git/ref/heads/{quote(branch, safe='')}")
        if status == 404:
            return None
        obj = data.get("object")
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if (status != 200 or data.get("ref") != f"refs/heads/{branch}"
                or not isinstance(obj, dict) or obj.get("type") != "commit" or not isinstance(sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", sha)):
            raise TGitError("github_ref_unavailable", "Cannot prove the exact source reference",
                            exit_code=EXIT_UNKNOWN, details={"http_status": status})
        return sha

    def create_ref(self, branch: str, sha: str) -> bool:
        status, data = self.request("POST", f"{self.prefix}/git/refs",
                                    {"ref": f"refs/heads/{branch}", "sha": sha})
        obj = data.get("object")
        return (status == 201 and data.get("ref") == f"refs/heads/{branch}"
                and isinstance(obj, dict) and obj.get("sha") == sha
                and obj.get("type") == "commit")
