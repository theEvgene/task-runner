"""Validate the configured GitLab destination and observed MR identity."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Sequence

from .proc import last_json_object
from .readers_gitlab import read_gitlab_mr

from .errors import EXIT_CONFLICT, EXIT_UNKNOWN, TGitError
from .readers import parse_gitlab_url

SCRIPTS = Path(__file__).resolve().parents[1]
_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _fail(code: str, message: str, *, exit_code: int = EXIT_UNKNOWN,
          **details: Any) -> None:
    raise TGitError(code, message, exit_code=exit_code, details=details)


class MirrorPrIdentityMixin:
    def _mr_identity(self, url: Any) -> dict[str, Any]:
        if not isinstance(url, str) or not url.strip():
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab MR URL is missing", exit_code=EXIT_CONFLICT)
        try:
            ident = parse_gitlab_url(url)
        except TGitError as error:
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab MR URL is invalid", exit_code=EXIT_CONFLICT,
                  reason=error.code)
        expected_host = str(self.config.get("_gitlab_host") or "").lower()
        expected_project = str(self.config.get("_gitlab_project") or "")
        if (ident["host"] != expected_host
                or ident["project"].lower() != expected_project.lower()):
            _fail(
                "mirror-pr-mr-identity-mismatch",
                "GitLab MR does not belong to the configured host/project",
                exit_code=EXIT_CONFLICT,
                expected_host=expected_host, observed_host=ident["host"],
                expected_project=expected_project, observed_project=ident["project"],
            )
        return ident

    def _validate_observed_mr(
        self,
        observed: dict[str, Any],
        *,
        expected_url: str | None = None,
        source_branch: str | None = None,
        target_branch: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(observed, dict) or not isinstance(
                observed.get("identity"), dict):
            _fail("mirror-pr-mr-invalid", "GitLab MR observation is malformed")
        ident = self._mr_identity(observed["identity"].get("url"))
        if expected_url is not None:
            expected = self._mr_identity(expected_url)
            if ident["url"] != expected["url"]:
                _fail("mirror-pr-mr-identity-mismatch",
                      "GitLab MR readback returned a different MR identity",
                      exit_code=EXIT_CONFLICT, expected_url=expected["url"],
                      observed_url=ident["url"])
        if source_branch is not None \
                and observed.get("sourceRef") != source_branch:
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab MR source branch does not match the operation",
                  exit_code=EXIT_CONFLICT, expected=source_branch,
                  observed=observed.get("sourceRef"))
        if target_branch is not None \
                and observed.get("targetRef") != target_branch:
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab MR target branch does not match the operation",
                  exit_code=EXIT_CONFLICT, expected=target_branch,
                  observed=observed.get("targetRef"))
        if str(observed.get("state") or "").lower() != "opened":
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab MR is not open", exit_code=EXIT_CONFLICT,
                  url=ident["url"], state=observed.get("state"))
        normalized = dict(observed)
        normalized["identity"] = ident
        normalized["state"] = str(observed.get("state") or "").lower()
        if not isinstance(observed.get("draft"), bool):
            _fail("mirror-pr-mr-invalid", "GitLab MR draft flag is missing or invalid")
        for field in ("headSha", "baseSha", "startSha"):
            value = observed.get(field)
            if not isinstance(value, str) or not _SHA.fullmatch(value.lower()):
                _fail("mirror-pr-mr-invalid",
                      f"GitLab MR readback has no exact {field}", field=field,
                      url=ident["url"])
            normalized[field] = value.lower()
        return normalized

    def _mr_from_observation(self, mr: dict[str, Any]) -> dict[str, Any]:
        return {"url": mr["identity"]["url"],
                "draft": bool(mr["draft"]),
                "title": mr.get("title", ""),
                "source_branch": mr.get("sourceRef", ""),
                "target_branch": mr.get("targetRef", ""),
                "head_sha": str(mr.get("headSha") or "").lower(),
                "base_sha": str(mr.get("baseSha") or "").lower(),
                "start_sha": str(mr.get("startSha") or "").lower()}

    def _read_gitlab(self, mr_url: str) -> dict[str, Any]:
        expected = self._mr_identity(mr_url)["url"]

        def guarded_runner(argv: Sequence[str]) -> tuple[int, str, str]:
            code, out, err = self.runner(argv)
            parts = [str(part) for part in argv]
            if (len(parts) > 2 and parts[1].replace("\\", "/").endswith("/t-gitlab.py")
                    and parts[2] in ("overview", "diff")):
                payload = last_json_object(out)
                if isinstance(payload, dict):
                    command = parts[2]
                    payload_url = payload.get("mr_url")
                    if not isinstance(payload_url, str):
                        _fail("mirror-pr-mr-identity-mismatch",
                              f"GitLab {command} returned no MR identity",
                              exit_code=EXIT_CONFLICT, expected_url=expected)
                    observed_url = self._mr_identity(payload_url)["url"]
                    if observed_url != expected:
                        _fail("mirror-pr-mr-identity-mismatch",
                              f"GitLab {command} returned a different MR identity",
                              exit_code=EXIT_CONFLICT, expected_url=expected,
                              observed_url=observed_url)
                    if command == "overview":
                        overview_mr = payload.get("mr")
                        if not isinstance(overview_mr, dict) or not isinstance(overview_mr.get("draft"), bool):
                            _fail("mirror-pr-mr-identity-mismatch",
                                  "GitLab overview returned no MR metadata or draft flag",
                                  exit_code=EXIT_CONFLICT, expected_url=expected)
                        if overview_mr.get("iid") != self._mr_identity(expected)["iid"]:
                            _fail("mirror-pr-mr-identity-mismatch",
                                  "GitLab overview returned a different MR IID",
                                  exit_code=EXIT_CONFLICT, expected_url=expected,
                                  observed_iid=overview_mr.get("iid"))
            return code, out, err

        return read_gitlab_mr(expected, guarded_runner, scripts_dir=SCRIPTS,
                              common=self._gitlab_args(), repo=self.repo)
