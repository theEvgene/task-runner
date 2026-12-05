"""t-git: agent-first unified Git delivery CLI.

One entry point over the corporate GitLab side (Lenovo `dp glab` through the
signed LAN bridge, reached with the existing `t-gitlab` CLI) and the private
GitHub side (`gh` on Dell), plus the existing Dell-to-Lenovo delivery drivers.
This package adds orchestration and a read-only reconciler only; it owns no
transport, no queue protocol, and no credentials.
"""

from __future__ import annotations

SCHEMA_VERSION = "t-git/1"
LOG_SCHEMA_VERSION = "t-git/log/1"
COMPARE_SCHEMA_VERSION = "t-git-compare/1"
DELIVER_SCHEMA_VERSION = "t-git-deliver/1"
DEPS_SCHEMA_VERSION = "t-git-deps/1"
CONFIG_SCHEMA_VERSION = "t-git-deliver-config/1"
