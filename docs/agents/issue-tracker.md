# Issue tracker: GitHub

Issues and specs live in `theEvgene/task-runner`. Select the target by its GitHub URL or explicit `OWNER/REPO`, independently of the working directory.

- Read issue metadata first. Fetch the body or comments when the task needs them.
- Pass multiline issue, PR and comment text with `--body-file`. Use the `pr` skill for PR descriptions.
- Use `managed_merge.py` for checked merges and `resolve-github-issue` for managed issue closure.
- Publish branches with `git push`. Use `mirror-mr` for GitLab-to-GitHub mirroring and `t-gitlab` for corporate GitLab operations.

## Pull requests as a triage surface

**PRs as a request surface: no.**
