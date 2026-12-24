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


def test_minutes_bounded_positive_int(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("T_ROUTING_STATE_DIR", str(tmp_path))
    for bad in ("0", "-5", str(routing_guard.MAX_MINUTES + 1)):
        rc = routing_guard.main(
            [
                "disable",
                "--service",
                "gitlab",
                "--command",
                "glab mr view 1",
                "--minutes",
                bad,
                "--user-authorized",
            ]
        )
        assert rc != 0
    assert routing_guard.is_disabled("gitlab", "glab mr view 1") is False


def test_expiry_and_exact_command_with_secret_free_audit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("T_ROUTING_STATE_DIR", str(tmp_path))
    now = 1_000_000.0
    monkeypatch.setattr(routing_guard.time, "time", lambda: now)

    secret_cmd = "glab mr view --token glpat-secret-123"
    rc = routing_guard.main(
        ["disable", "--service", "gitlab", "--command", secret_cmd, "--user-authorized"]
    )
    assert rc == 0
    assert routing_guard.is_disabled("gitlab", secret_cmd) is True
    assert routing_guard.is_disabled("gitlab", "glab mr view 2") is False
    assert routing_guard.is_disabled("jira", secret_cmd) is False

    # Advance past default 10 minutes
    now += 10 * 60 + 1
    assert routing_guard.is_disabled("gitlab", secret_cmd) is False

    rc = routing_guard.main(["enable", "--service", "gitlab", "--command", secret_cmd])
    assert rc == 0
    assert routing_guard.is_disabled("gitlab", secret_cmd) is False
    audit_text = (tmp_path / routing_guard.AUDIT_FILENAME).read_text(encoding="utf-8")
    assert "glpat-secret-123" not in audit_text
    records = [json.loads(line) for line in audit_text.strip().splitlines()]
    assert [r["action"] for r in records] == ["disable", "enable"]
    assert records[0]["minutes"] == routing_guard.DEFAULT_MINUTES
    assert all("command_sha256" in r for r in records)


def test_help_json(capsys) -> None:
    rc = routing_guard.main(["--help", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "routing-guard-cli/1"
    assert "disable" in payload["subcommands"]
    assert "enable" in payload["subcommands"]
    assert "status" in payload["subcommands"]


def test_failed_audit_never_grants_exception_and_enable_still_restores(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("T_ROUTING_STATE_DIR", str(tmp_path))
    audit_dir = tmp_path / routing_guard.AUDIT_FILENAME
    audit_dir.mkdir()
    secret_cmd = "glab mr view --token glpat-secret-999"

    rc = routing_guard.main(
        ["disable", "--service", "gitlab", "--command", secret_cmd, "--user-authorized"]
    )
    assert rc != 0
    err = json.loads(capsys.readouterr().err)
    assert err["error"] == "audit_write_failed"
    assert "glpat-secret-999" not in json.dumps(err)
    assert routing_guard.is_disabled("gitlab", secret_cmd) is False

    # Even if state was disabled earlier, enable still restores when audit is a directory
    rc = routing_guard.main(["enable", "--service", "gitlab", "--command", secret_cmd])
    assert rc == 0
    assert routing_guard.is_disabled("gitlab", secret_cmd) is False
