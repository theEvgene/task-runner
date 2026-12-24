"""Offline contract tests for bilingual command intent search (in-memory FTS5)."""

from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab import SCHEMA_VERSION  # noqa: E402
from t_gitlab import spec as spec_mod  # noqa: E402
from t_gitlab.intent_search import (  # noqa: E402
    INTENT_SYNONYMS,
    MAX_SEARCH_LIMIT,
    search_commands,
)
from t_gitlab.models import EXIT_INVALID, TGitlabError  # noqa: E402


class IntentSearchContractTests(unittest.TestCase):
    def _assert_payload(self, payload: dict, limit: int) -> None:
        self.assertEqual(
            set(payload),
            {"schema", "ok", "command", "results", "next_actions"},
        )
        self.assertEqual(payload["schema"], SCHEMA_VERSION)
        self.assertEqual(payload["schema"], "t-gitlab/1")
        self.assertIs(payload["ok"], True)
        self.assertEqual(payload["command"], "search")
        self.assertIsInstance(payload["results"], list)
        self.assertLessEqual(len(payload["results"]), limit)
        self.assertIsInstance(payload["next_actions"], list)
        kinds = [action["kind"] for action in payload["next_actions"]]
        self.assertEqual(len(kinds), len(set(kinds)))
        commands = [item["command"] for item in payload["results"]]
        self.assertEqual(len(commands), len(set(commands)))
        for item in payload["results"]:
            self.assertEqual(set(item), {"command", "description", "help"})
            name = item["command"]
            self.assertIsNotNone(spec_mod.get_command_spec(name))
            self.assertEqual(item["description"], spec_mod.get_command_spec(name)["summary"])
            self.assertEqual(item["help"], f"t-gitlab {name} --help --json")

    def test_contract_default_limit_and_help_format(self) -> None:
        payload = search_commands("merge mr")
        self._assert_payload(payload, 5)
        self.assertTrue(payload["results"])
        self.assertEqual(payload["results"][0]["command"], "merge-mr")
        self.assertTrue(payload["next_actions"])
        self.assertEqual(payload["next_actions"][0]["kind"], "help")
        self.assertIn("t-gitlab merge-mr --help --json", payload["next_actions"][0]["command"])

    def test_every_command_spec_has_synonyms_and_is_found_by_own_name(self) -> None:
        for spec in spec_mod.COMMAND_SPECS:
            name = spec["name"]
            with self.subTest(command=name):
                self.assertIn(name, INTENT_SYNONYMS)
                self.assertTrue(INTENT_SYNONYMS[name])
                payload = search_commands(name, limit=5)
                self._assert_payload(payload, 5)
                self.assertTrue(payload["results"])
                self.assertEqual(payload["results"][0]["command"], name)

    def test_dynamic_metadata_reads_live_command_specs(self) -> None:
        original = list(spec_mod.COMMAND_SPECS)
        patched = [
            {**spec, "summary": "Patched overview summary marker"}
            if spec["name"] == "overview"
            else spec
            for spec in original
        ]
        with mock.patch.object(spec_mod, "COMMAND_SPECS", patched):
            payload = search_commands("overview", limit=1)
        self.assertEqual(payload["results"][0]["command"], "overview")
        self.assertEqual(payload["results"][0]["description"], "Patched overview summary marker")

        added = {
            "name": "teleport-mr",
            "kind": "write",
            "supports_plan": True,
            "summary": "Teleport an MR between hosts",
            "options": [{"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"}],
            "constraints": ["experimental dynamic command"],
        }
        with mock.patch.object(spec_mod, "COMMAND_SPECS", [*original, added]):
            payload = search_commands("teleport mr", limit=1)
            self._assert_payload(payload, 1)
        self.assertEqual(payload["results"][0]["command"], "teleport-mr")
        self.assertEqual(payload["results"][0]["description"], "Teleport an MR between hosts")
        self.assertEqual(payload["results"][0]["help"], "t-gitlab teleport-mr --help --json")

    def test_uses_in_memory_fts5_without_persistent_files(self) -> None:
        real_connect = sqlite3.connect
        calls: list[tuple[tuple, dict]] = []

        def spy(*args, **kwargs):
            calls.append((args, kwargs))
            return real_connect(*args, **kwargs)

        with mock.patch("t_gitlab.intent_search.sqlite3.connect", side_effect=spy):
            payload = search_commands("discussions", limit=2)
        self.assertTrue(payload["results"])
        self.assertTrue(calls)
        self.assertEqual(calls[0][0][0], ":memory:")

    def test_limit_is_bounded_and_stable(self) -> None:
        first = search_commands("mr", limit=3)
        second = search_commands("mr", limit=3)
        self.assertEqual(first, second)
        self.assertEqual(len(first["results"]), 3)
        self._assert_payload(search_commands("mr", limit=1), 1)
        self._assert_payload(search_commands("mr", limit=MAX_SEARCH_LIMIT), MAX_SEARCH_LIMIT)

    def test_no_match_returns_guidance(self) -> None:
        payload = search_commands("zzzzunlikelytokenx", limit=5)
        self._assert_payload(payload, 5)
        self.assertEqual(payload["results"], [])
        commands = [action["command"] for action in payload["next_actions"]]
        self.assertIn("t-gitlab --help --json", commands)
        reasons = " ".join(action["reason"].lower() for action in payload["next_actions"])
        self.assertIn("no command matched", reasons)

        stopwords_only = search_commands("the and после")
        self._assert_payload(stopwords_only, 5)
        self.assertEqual(stopwords_only["results"], [])
        self.assertTrue(stopwords_only["next_actions"])


class IntentSearchBilingualRankingTests(unittest.TestCase):
    def _assert_top(self, query: str, expected: str) -> None:
        with self.subTest(query=query):
            payload = search_commands(query, limit=5)
            self.assertEqual(payload["schema"], "t-gitlab/1")
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["results"])
            self.assertEqual(payload["results"][0]["command"], expected)

    def test_russian_intents(self) -> None:
        cases = [
            ("поиск обсуждений", "discussions"),
            ("влить после апрува", "merge-mr"),
            ("авто мерж", "auto-merge"),
            ("одобрить mr", "approve"),
            ("лог джобы", "job-log"),
            ("перезапустить джобу", "job-retry"),
            ("ребейз", "rebase"),
            ("создать mr", "create-mr"),
            ("закрыть mr", "close-mr"),
            ("перевести в драфт", "set-draft"),
            ("проверить пайплайн", "pipeline-verify"),
            ("артефакты джобы", "job-artifacts"),
            ("прочитать чанк", "read-chunk"),
            ("сценарии работы", "workflows"),
            ("проверить аргументы", "validate"),
            ("статус операции", "status"),
            ("восстановить операцию", "resume"),
            ("запустить eval", "eval"),
            ("применить коммит", "apply-commit"),
            ("источник ветки", "source-identity"),
            ("добавить изображение", "append-image"),
            ("комментарий к строке", "comment-line"),
            ("ответить в обсуждении", "reply"),
            ("решить обсуждение", "resolve"),
            ("исправить mr", "remediate-mr"),
            ("план исправлений", "remediation-overview"),
        ]
        for query, expected in cases:
            self._assert_top(query, expected)

    def test_english_intents(self) -> None:
        cases = [
            ("search discussions", "discussions"),
            ("merge after approval", "merge-mr"),
            ("auto merge", "auto-merge"),
            ("approve mr", "approve"),
            ("job log", "job-log"),
            ("retry failed job", "job-retry"),
            ("rebase", "rebase"),
            ("create mr", "create-mr"),
            ("convert to draft", "set-draft"),
            ("close mr", "close-mr"),
            ("pipeline verify", "pipeline-verify"),
            ("mr summary", "mr-summary"),
            ("ci wait", "ci-wait"),
            ("job artifacts", "job-artifacts"),
            ("read chunk", "read-chunk"),
            ("validate command", "validate"),
            ("operation status", "status"),
            ("resume operation", "resume"),
            ("workflow examples", "workflows"),
            ("run evals", "eval"),
            ("inline comment", "comment-line"),
            ("reply to discussion", "reply"),
            ("resolve discussion", "resolve"),
            ("apply commit", "apply-commit"),
            ("source identity", "source-identity"),
            ("mr overview", "overview"),
            ("fix blockers", "remediate-mr"),
            ("remediation plan", "remediation-overview"),
            ("append image", "append-image"),
            ("routing guard", "routing"),
        ]
        for query, expected in cases:
            self._assert_top(query, expected)

    def test_auto_merge_variants_rank_auto_merge_first(self) -> None:
        for query in (
            "auto-merge history",
            "enable auto merge",
            "exclude mr auto merge",
            "история авто мержа",
            "исключить mr из авто мержа",
            "автоматическое слияние",
        ):
            self._assert_top(query, "auto-merge")


class IntentSearchValidationAndHostileInputTests(unittest.TestCase):
    def test_invalid_query_and_limit_raise_central_tgitlab_error(self) -> None:
        for bad_query in (None, 42, b"merge", ["merge"], {"query": "merge"}):
            with self.subTest(query=bad_query):
                with self.assertRaises(TGitlabError) as raised:
                    search_commands(bad_query)
                self.assertEqual(raised.exception.code, "invalid_search_query")
                self.assertEqual(raised.exception.exit_code, EXIT_INVALID)
        for blank in ("", "   ", "\t\n"):
            with self.subTest(blank=repr(blank)):
                with self.assertRaises(TGitlabError) as raised:
                    search_commands(blank)
                self.assertEqual(raised.exception.code, "invalid_search_query")
                self.assertEqual(raised.exception.exit_code, EXIT_INVALID)
        for bad_limit in (0, -1, MAX_SEARCH_LIMIT + 1, True, False, "5", 2.5, None):
            with self.subTest(limit=bad_limit):
                with self.assertRaises(TGitlabError) as raised:
                    search_commands("merge", limit=bad_limit)
                self.assertEqual(raised.exception.code, "invalid_search_limit")
                self.assertEqual(raised.exception.exit_code, EXIT_INVALID)

    def test_hostile_queries_are_sanitized_and_never_break_fts(self) -> None:
        hostile = [
            "'; DROP TABLE intent_fts; --",
            '" OR 1=1 --',
            "merge' OR '1'='1",
            'merge" OR "discussions',
            "NEAR(merge mr, 2)",
            "* ^ : - + ( ) { } [ ]",
            "merge\x00mr",
            "\x1b[31mmerge\x1b[0m",
            "a" * 10000,
            "обсуждения'; DELETE FROM commands; --",
            '"' * 200,
        ]
        for query in hostile:
            with self.subTest(query=query[:40]):
                payload = search_commands(query, limit=3)
                self.assertEqual(set(payload), {"schema", "ok", "command", "results", "next_actions"})
                self.assertEqual(payload["schema"], "t-gitlab/1")
                self.assertIs(payload["ok"], True)
                self.assertEqual(payload["command"], "search")
                self.assertLessEqual(len(payload["results"]), 3)
                for item in payload["results"]:
                    self.assertEqual(set(item), {"command", "description", "help"})
                    self.assertIsNotNone(spec_mod.get_command_spec(item["command"]))
                    self.assertEqual(item["help"], f"t-gitlab {item['command']} --help --json")

        injection = search_commands("'; DROP TABLE intent_fts; --", limit=5)
        self.assertIs(injection["ok"], True)
        self.assertLessEqual(len(injection["results"]), 5)

        punctuation_only = search_commands('"*!()[]"', limit=5)
        self.assertIs(punctuation_only["ok"], True)
        self.assertEqual(punctuation_only["results"], [])
        self.assertTrue(punctuation_only["next_actions"])


if __name__ == "__main__":
    unittest.main()
