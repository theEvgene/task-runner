"""Prove an open MR's source identity with GitLab readbacks."""
from urllib.parse import quote

from . import SCHEMA_VERSION
from .models import EXIT_BLOCKED, EXIT_OK, TGitlabError, parse_mr_url, validate_branch, validate_project_path, validate_sha


def source_identity(client, url):
    ident = parse_mr_url(url)
    host = ident["host"]
    mr_path = f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}"

    def deny():
        raise TGitlabError("source_identity_unproven", "MR source identity or branch head could not be proven", exit_code=EXIT_BLOCKED)

    mr = client.get(host, mr_path)
    if not isinstance(mr, dict) or mr.get("state") != "opened":
        deny()
    project_id = mr.get("source_project_id")
    if type(project_id) is not int or project_id <= 0:
        deny()
    try:
        branch = validate_branch(mr.get("source_branch") or "")
        sha = validate_sha(mr.get("sha") or "").lower()
        project = client.get(host, f"/projects/{project_id}")
        if not isinstance(project, dict) or project.get("id") != project_id:
            deny()
        path = validate_project_path(project.get("path_with_namespace") or "")
        mapped = client.get(host, f"/projects/{quote(path, safe='')}")
        if not isinstance(mapped, dict) or mapped.get("id") != project_id or mapped.get("path_with_namespace") != path:
            deny()
        tip = client.get(host, f"/projects/{project_id}/repository/branches/{quote(branch, safe='')}")
        if not isinstance(tip, dict) or tip.get("name") != branch or not isinstance(tip.get("commit"), dict) or tip["commit"].get("id", "").lower() != sha:
            deny()
        after = client.get(host, mr_path)
        if not isinstance(after, dict) or after.get("state") != "opened" or after.get("source_project_id") != project_id or after.get("source_branch") != branch or str(after.get("sha") or "").lower() != sha:
            deny()
    except (TypeError, AttributeError):
        deny()
    from . import mr_advisory

    diagnostics = mr_advisory.collect(client, url, after)
    result = {"schema": SCHEMA_VERSION, "ok": True, "command": "source-identity", "host": host, "project": path, "source_branch": branch, "head": sha, "next_actions": []}
    if diagnostics is not None:
        result["diagnostics"] = diagnostics
    return result, EXIT_OK
