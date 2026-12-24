from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import routing_guard  # noqa: E402


def test_default_protected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("T_ROUTING_STATE_DIR", str(tmp_path))
    assert routing_guard.is_disabled("gitlab", "glab mr view 1") is False
    rc = routing_guard.main(["status", "--service", "gitlab", "--command", "glab mr view 1"])
    assert rc == 0


def test_disable_requires_user_authorized(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("T_ROUTING_STATE_DIR", str(tmp_path))
    rc = routing_guard.main(["disable", "--service", "jira", "--command", "jira issue view T-1"])
    assert rc != 0
    assert routing_guard.is_disabled("jira", "jira issue view T-1") is False


def test_exact_command_disable_and_enable_with_secret_free_audit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("T_ROUTING_STATE_DIR", str(tmp_path))
    secret_cmd = "glab mr view --token glpat-secret-123"

    rc = routing_guard.main(
        ["disable", "--service", "gitlab", "--command", secret_cmd, "--user-authorized"]
    )
    assert rc == 0
    assert routing_guard.is_disabled("gitlab", secret_cmd) is True
    assert routing_guard.is_disabled("gitlab", "glab mr view 2") is False
    assert routing_guard.is_disabled("jira", secret_cmd) is False

    rc = routing_guard.main(["enable", "--service", "gitlab", "--command", secret_cmd])
    assert rc == 0
    assert routing_guard.is_disabled("gitlab", secret_cmd) is False

    audit_text = (tmp_path / routing_guard.AUDIT_FILENAME).read_text(encoding="utf-8")
    assert "glpat-secret-123" not in audit_text
    records = [json.loads(line) for line in audit_text.strip().splitlines()]
    assert [r["action"] for r in records] == ["disable", "enable"]
    assert all("command_sha256" in r for r in records)
