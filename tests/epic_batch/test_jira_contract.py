"""Offline contract tests for jira_reads against local t-jira shapes."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Iterator

EnvInfo = dict[str, str]

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from epic_batch_lib.adapters import (  # noqa: E402
    AdapterClient,
    AdapterResult,
    extract_mr_urls,
)
from epic_batch_lib.jira_reads import (  # noqa: E402
    epic_fields,
    extract_meta,
    hydrate_stored_jira,
    read_compact_fields,
    read_extract,
    subtask_entries_from_fields,
)

MR7 = "https://gitlab.example/group/project/-/merge_requests/7"
CHUNK_ID = "123e4567-e89b-42d3-a456-426614174000"
UPDATED = "2026-11-15T12:00:00.000+0300"


@contextmanager
def _loopback_jira(
    issues: dict[str, dict[str, Any]],
    comments: dict[str, list[dict[str, Any]]],
) -> Iterator[EnvInfo]:
    state: dict[str, Any] = {
        "origin": "",
        "requests": [],
        "issues": issues,
        "comments": comments,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def _json(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            state["requests"].append(self.path)
            path = self.path.split("?", 1)[0]
            prefix = "/rest/api/2/issue/"
            if path.startswith(prefix):
                tail = path[len(prefix) :]
                if tail.endswith("/comment"):
                    key = tail[: -len("/comment")]
                    items = state["comments"].get(key, [])
                    self._json(
                        200,
                        {
                            "startAt": 0,
                            "maxResults": 50,
                            "total": len(items),
                            "comments": items,
                        },
                    )
                    return
                fields = state["issues"].get(tail)
                if fields is not None:
                    self._json(
                        200,
                        {
                            "id": tail.split("-", 1)[1],
                            "key": tail,
                            "self": f"{state['origin']}{path}",
                            "fields": fields,
                        },
                    )
                    return
            self._json(404, {"errorMessages": ["fixture missing"]})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    origin = f"http://127.0.0.1:{server.server_port}"
    state["origin"] = origin
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    tmp = tempfile.mkdtemp(prefix="jira-contract-")
    env = dict(os.environ)
    for name in ("T_JIRA_HTTP_AUTH", "T_JIRA_READ_EXECUTOR", "T_JIRA_MODE"):
        env.pop(name, None)
    env.update(
        {
            "JIRA_PROTOCOL_TEST_MODE": "1",
            "JIRA_BASE_URL": origin,
            "JIRA_SESSION_COOKIE": "fixture-session",
            "JIRA_ATL_TOKEN": "fixture-atl",
            "T_JIRA_CHUNK_DIR": str(Path(tmp) / "chunks"),
            "T_JIRA_STATE_DIR": str(Path(tmp) / "state"),
            "T_JIRA_LOG_FILE": str(Path(tmp) / "t-jira.jsonl"),
        }
    )
    try:
        yield env
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


def _client(env: EnvInfo) -> AdapterClient:
    node = shutil.which("node")
    return AdapterClient(
        repo_root=REPO_ROOT,
        timeout=30,
        env=env,
        jira_argv=[str(node), str(REPO_ROOT / "scripts" / "t-jira.mjs")],
    )


class JiraReadsShapeRegressionTests(unittest.TestCase):
    def test_partial_unobserved_subtasks_keep_valid_children(self) -> None:
        payload = {
            "schema": "jira-protocol-result/2",
            "operation": "read-fields",
            "key": "LEL-100",
            "requested": [
                "summary",
                "status",
                "assignee",
                "flagged",
                "parent",
                "subtasks",
            ],
            "fields": {
                "summary": {"state": "value", "value": "Epic title"},
                "status": {
                    "state": "unobserved",
                    "value": None,
                    "reason": "field_unobserved_permission_or_configuration",
                },
                "assignee": {"state": "empty", "value": None},
                "flagged": {
                    "state": "unobserved",
                    "value": None,
                    "reason": "field_unobserved_permission_or_configuration",
                },
                "parent": {"state": "empty", "value": None},
                "subtasks": {
                    "state": "unobserved",
                    "value": [
                        {"key": "LEL-101", "summary": "Sub one", "status": "Open"},
                        {"key": None, "summary": "Broken child", "status": None},
                    ],
                    "reason": "malformed_child_entries",
                },
            },
            "completeness": {"comprehensive": False},
        }
        self.assertEqual(
            subtask_entries_from_fields(payload),
            [{"key": "LEL-101", "summary": "Sub one", "status": "Open"}],
        )
        # Scalar fields still require an observed value/empty state.
        self.assertEqual(epic_fields(payload), {"summary": "Epic title"})

    def test_unobserved_subtasks_without_value_are_empty(self) -> None:
        payload = {
            "fields": {
                "subtasks": {
                    "state": "unobserved",
                    "value": None,
                    "reason": "field_unobserved_permission_or_configuration",
                }
            }
        }
        self.assertEqual(subtask_entries_from_fields(payload), [])

    def test_stored_chunk_limit_applies_to_final_chunk(self) -> None:
        raw = json.dumps({"a": "12345678901234567890"}, separators=(",", ":"))
        split = len(raw) - 6
        limit = len(raw) - 3

        class _Client:
            def __init__(self) -> None:
                self.calls: list[list[str]] = []

            def jira(self, args: list[str]) -> AdapterResult:
                self.calls.append(args)
                offset = int(args[args.index("--offset") + 1])
                if offset == 0:
                    text = raw[:split]
                    next_offset: int | None = split
                else:
                    text = raw[offset:]
                    next_offset = None
                return AdapterResult(
                    exit_code=0,
                    timed_out=False,
                    payload={
                        "ok": True,
                        "id": CHUNK_ID,
                        "offset": offset,
                        "text": text,
                        "next_offset": next_offset,
                    },
                    stderr="",
                )

        client = _Client()
        failures: list[dict[str, Any]] = []
        truncations: list[dict[str, Any]] = []
        parsed, raw_text, complete = hydrate_stored_jira(
            client,  # type: ignore[arg-type]
            CHUNK_ID,
            target="LEL-100",
            max_result_bytes=limit,
            failures=failures,
            truncations=truncations,
        )
        self.assertIsNone(parsed)
        self.assertFalse(complete)
        self.assertEqual(failures, [])
        self.assertEqual(
            truncations,
            [
                {
                    "reason": "jira_result_limit_exceeded",
                    "target": "LEL-100",
                    "limit_bytes": limit,
                }
            ],
        )
        self.assertLessEqual(len(raw_text.encode("utf-8")), limit)
        self.assertEqual(len(client.calls), 2)


@unittest.skipUnless(shutil.which("node"), "Node required for local t-jira contract")
class ActualTJiraContractTests(unittest.TestCase):
    def _issue_fixture(self) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        issues = {
            "LEL-100": {
                "summary": "Epic title",
                "status": {"name": "In Progress", "id": "3"},
                "assignee": {"name": "dev", "key": "dev", "displayName": "Dev"},
                "customfield_10641": None,
                "parent": None,
                "description": f"Epic body {MR7}",
                "updated": UPDATED,
                "attachment": [],
                "issuelinks": [
                    {
                        "id": "3",
                        "type": {"id": "1", "name": "Blocks"},
                        "outwardIssue": {
                            "id": "99",
                            "key": "ABC-99",
                            "fields": {"summary": "Linked"},
                        },
                    }
                ],
                "subtasks": [
                    {
                        "id": "101",
                        "key": "LEL-101",
                        "fields": {
                            "summary": "Sub one",
                            "status": {"name": "To Do"},
                        },
                    },
                    {
                        "id": "102",
                        "key": "LEL-102",
                        "fields": {
                            "summary": "Sub two",
                            "status": {"name": "Done"},
                        },
                    },
                ],
            },
            "LEL-101": {
                "summary": "Sub one",
                "status": {"name": "To Do", "id": "1"},
                "assignee": None,
                "customfield_10641": None,
                "parent": {
                    "id": "100",
                    "key": "LEL-100",
                    "fields": {"summary": "Epic title"},
                },
                "description": "Subtask body",
                "updated": UPDATED,
                "attachment": [],
                "issuelinks": [],
            },
            "LEL-102": {
                "summary": "Sub two",
                "status": {"name": "Done", "id": "2"},
                "assignee": None,
                "customfield_10641": None,
                "parent": {
                    "id": "100",
                    "key": "LEL-100",
                    "fields": {"summary": "Epic title"},
                },
                "description": "Subtask body",
                "updated": UPDATED,
                "attachment": [],
                "issuelinks": [],
            },
        }
        comments = {"LEL-100": [{"id": "1", "body": f"see {MR7}"}]}
        return issues, comments

    def test_real_read_fields_and_extract_shapes(self) -> None:
        issues, comments = self._issue_fixture()
        with _loopback_jira(issues, comments) as env:
            client = _client(env)
            failures: list[dict[str, Any]] = []
            truncations: list[dict[str, Any]] = []
            epic_payload = read_compact_fields(
                client, "LEL-100", include_subtasks=True, failures=failures
            )
            self.assertEqual(failures, [])
            self.assertEqual(
                epic_fields(epic_payload),
                {
                    "summary": "Epic title",
                    "status": "In Progress",
                    "assignee": {"login": "dev", "displayName": "Dev"},
                    "flagged": False,
                },
            )
            self.assertEqual(
                subtask_entries_from_fields(epic_payload),
                [
                    {"key": "LEL-101", "summary": "Sub one", "status": "To Do"},
                    {"key": "LEL-102", "summary": "Sub two", "status": "Done"},
                ],
            )
            sub_payload = read_compact_fields(
                client, "LEL-101", include_subtasks=False, failures=failures
            )
            self.assertEqual(
                epic_fields(sub_payload),
                {
                    "summary": "Sub one",
                    "status": "To Do",
                    "flagged": False,
                    "parent": {"key": "LEL-100", "summary": "Epic title"},
                },
            )
            extract_payload, _raw, address = read_extract(
                client,
                "LEL-100",
                max_result_bytes=128000,
                failures=failures,
                truncations=truncations,
            )
            self.assertIsNone(address)
            self.assertEqual(failures, [])
            self.assertEqual(truncations, [])
            meta = extract_meta(extract_payload)
            self.assertEqual(meta["summary"], "Epic title")
            self.assertEqual(meta["status"], "In Progress")
            self.assertEqual(meta["comments_count"], 1)
            self.assertEqual(meta["issue_links"], ["ABC-99"])
            self.assertEqual(meta["extract_completeness"], {"comprehensive": True})
            self.assertIn(MR7, meta["description_excerpt"])
            self.assertIn(MR7, extract_mr_urls(extract_payload))

    def test_real_malformed_child_read_fields_keeps_valid_children(self) -> None:
        issues, comments = self._issue_fixture()
        issues["LEL-100"]["subtasks"].append(
            {"id": "bad", "key": None, "fields": {"summary": "Broken child"}}
        )
        with _loopback_jira(issues, comments) as env:
            failures: list[dict[str, Any]] = []
            payload = read_compact_fields(
                _client(env), "LEL-100", include_subtasks=True, failures=failures
            )
            self.assertEqual(payload["fields"]["subtasks"]["state"], "unobserved")
            self.assertEqual(
                subtask_entries_from_fields(payload),
                [
                    {"key": "LEL-101", "summary": "Sub one", "status": "To Do"},
                    {"key": "LEL-102", "summary": "Sub two", "status": "Done"},
                ],
            )
            self.assertTrue(
                any(
                    item["stage"] == "t-jira.read-fields"
                    and item["code"] == "incomplete_result"
                    for item in failures
                )
            )

    def test_real_stored_extract_hydrates_via_read_chunk_and_respects_limit(self) -> None:
        description = f"see {MR7} " + ("Bounded Cyrillic text " * 700)
        issues = {
            "LEL-100": {
                "summary": "Epic title",
                "status": {"name": "In Progress", "id": "3"},
                "assignee": {"name": "dev", "key": "dev", "displayName": "Dev"},
                "parent": None,
                "description": description,
                "updated": UPDATED,
                "attachment": [],
                "issuelinks": [],
            }
        }
        with _loopback_jira(issues, {"LEL-100": []}) as env:
            client = _client(env)
            failures: list[dict[str, Any]] = []
            truncations: list[dict[str, Any]] = []
            payload, raw, address = read_extract(
                client,
                "LEL-100",
                max_result_bytes=128000,
                failures=failures,
                truncations=truncations,
            )
            self.assertIsNotNone(address)
            assert address is not None
            self.assertEqual(address["kind"], "jira_result")
            self.assertEqual(address["offset"], 0)
            self.assertEqual(failures, [])
            self.assertEqual(truncations, [])
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertIn(MR7, raw)
            self.assertIn(MR7, extract_meta(payload)["description_excerpt"])
            self.assertIn(MR7, extract_mr_urls(payload))

            failures = []
            truncations = []
            limited, limited_raw, limited_address = read_extract(
                client,
                "LEL-100",
                max_result_bytes=4096,
                failures=failures,
                truncations=truncations,
            )
            self.assertIsNone(limited)
            self.assertIsNotNone(limited_address)
            self.assertEqual(failures, [])
            self.assertEqual(
                [item["reason"] for item in truncations],
                ["jira_result_limit_exceeded"],
            )
            self.assertLessEqual(len(limited_raw.encode("utf-8")), 4096)


if __name__ == "__main__":
    unittest.main()
