"""Offline auto-merge eval scenario: help discovery, invalid input, observe-only plan recovery."""

from __future__ import annotations

from unittest import mock


def check_auto_merge_eval(harness, call, record) -> None:
    posts_before = harness.post_count
    guard = (
        mock.patch("t_gitlab.cli.execute_via_bridge", side_effect=AssertionError("auto-merge eval must not dispatch")),
        mock.patch("t_gitlab.cli.execute_local", side_effect=AssertionError("auto-merge eval must not execute locally")),
    )
    with guard[0], guard[1]:
        c_help, help_out = call(["auto-merge", "--help", "--json"])
        c_bad, bad_out = call([
            "auto-merge", "enable", "--host", "bad host", "--project", "group/proj",
            "--target-branch", "main", "--observe-only", "--plan",
        ])
        c_plan, plan_out = call([
            "auto-merge", "enable", "--host", "GitLab.Example", "--project", "group/proj",
            "--target-branch", "main", "--observe-only", "--plan",
        ])
    help_ok = (
        c_help == 0 and isinstance(help_out, dict) and help_out.get("ok") is True
        and help_out.get("command", {}).get("name") == "auto-merge"
        and help_out["command"].get("supports_plan") is True
        and any(opt.get("name") == "--observe-only" for opt in help_out["command"].get("options", []))
        and any("positional action" in str(item) for item in help_out["command"].get("constraints", []))
    )
    invalid_ok = (
        c_bad == 2 and isinstance(bad_out, dict) and bad_out.get("ok") is False
        and bad_out.get("error", {}).get("code") == "invalid_host"
    )
    plan_ok = (
        c_plan == 0 and isinstance(plan_out, dict) and plan_out.get("ok") is True
        and plan_out.get("planned") is True and plan_out.get("action") == "enable"
        and plan_out.get("validated_params") == {
            "action": "enable", "host": "gitlab.example", "project": "group/proj",
            "observe_only": True, "resolve_discussions": False, "target_branch": "main",
        }
        and plan_out.get("next_actions") == []
    )
    no_side_effects = harness.post_count == posts_before
    record(
        "auto_merge_help_invalid_then_observe_only_plan",
        help_ok and invalid_ok and plan_ok and no_side_effects,
        expected_calls=3,
        error_recovery=True,
    )
