"""Offline tests for bounded Lenovo auto-merge operator feedback."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab import auto_feedback, auto_runtime  # noqa: E402
from t_gitlab.auto_store import Store  # noqa: E402
from t_gitlab.models import EXIT_BLOCKED, EXIT_OK  # noqa: E402

URL1 = "https://gitlab.example/group/app/-/merge_requests/1"
URL2 = "https://gitlab.example/group/app/-/merge_requests/2"
SECRET = "glpat-SECRET-token-value"


class FakeScheduler:
    def __init__(self):
        self.tasks, self.calls = {}, []

    @staticmethod
    def _opt(args, flag):
        return args[args.index(flag) + 1]

    def _done(self, argv, code, out="", err=""):
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr=err)

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        args, action = list(argv[1:]), (argv[1] if len(argv) > 1 else "")
        if action == "/Query":
            xml = self.tasks.get(self._opt(args, "/TN"))
            if xml is None:
                return self._done(argv, 1, err="ERROR: The system cannot find the file specified.")
            return self._done(argv, 0, xml)
        if action == "/Create":
            xml = Path(self._opt(args, "/XML")).read_text(encoding="utf-16")
            self.tasks[self._opt(args, "/TN")] = xml
            return self._done(argv, 0, "SUCCESS")
        if action == "/Delete":
            self.tasks.pop(self._opt(args, "/TN"), None)
            return self._done(argv, 0, "SUCCESS")
        raise AssertionError(f"unexpected schtasks arguments: {args!r}")


def make_provider(log):
    class FakeProvider:
        def __init__(self):
            log.append("init")

        def user_id(self, host=None):
            log.append(("user_id", host))
            return 7

    return FakeProvider


def tick_result(**overrides):
    result = {
        "ok": True,
        "now": 1_700_000_000,
        "enabled": True,
        "observe_only": False,
        "discovered": 3,
        "blocked": None,
        "events": [
            {"url": URL1, "event": "observed", "token": SECRET},
            {"url": URL1, "event": "waiting", "reason": "approval"},
            {"url": URL2, "event": "waiting", "reason": "ci"},
            {"url": URL2, "event": "inspect_error", "error": "TimeoutError"},
            {"url": URL1, "event": "error", "error": "RuntimeError"},
            {"url": URL1, "event": "merged"},
            {"url": URL2, "event": "performed", "action": "rebase"},
            {"url": URL2, "event": "paused", "reason": "target_drift"},
            {"url": URL1, "event": "skipped", "reason": "excluded"},
            {"url": URL2, "event": "stopped", "reason": "disabled_or_observe_only"},
        ],
    }
    result.update(overrides)
    return result


class FeedbackCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "auto.sqlite3"
        self.scheduler = FakeScheduler()
        scheduler_patch = mock.patch.object(subprocess, "run", side_effect=self.scheduler.run)
        scheduler_patch.start()
        self.addCleanup(scheduler_patch.stop)
        self.provider_log = []
        provider_patch = mock.patch.object(auto_runtime, "Provider", make_provider(self.provider_log))
        provider_patch.start()
        self.addCleanup(provider_patch.stop)

    def params(self, **overrides):
        values = {
            "store_path": str(self.db),
            "host": "gitlab.example.com",
            "project": "group/app",
            "target_branch": "main",
            "mode": "lenovo",
        }
        values.update(overrides)
        return values

    def enable(self, **overrides):
        payload, code = auto_runtime.control("enable", self.params(**overrides))
        self.assertEqual(code, EXIT_OK, payload)
        return payload

    def status(self):
        payload, code = auto_runtime.control("status", self.params())
        self.assertEqual(code, EXIT_OK, payload)
        return payload

    def sync(self, result, now=1_700_000_050):
        with mock.patch.object(auto_runtime, "tick", return_value=dict(result)):
            return auto_runtime.control("sync", self.params(now=now))


class FeedbackStatusTests(FeedbackCase):
    def test_status_without_tick_is_none_and_enable_keeps_existing_config_shape(self):
        before = self.status()
        self.assertIsNone(before["last_tick"])
        self.assertNotIn(auto_feedback.FEEDBACK_KEY, before["config"])
        enabled = self.enable(observe_only=True)
        self.assertNotIn(auto_feedback.FEEDBACK_KEY, enabled["config"])
        self.assertNotIn(auto_feedback.FEEDBACK_KEY, Store(self.db).config())
        after = self.status()
        self.assertIsNone(after["last_tick"])
        self.assertEqual(after["config"]["observe_only"], True)
        self.assertNotIn(auto_feedback.FEEDBACK_KEY, after["config"])

    def test_sync_persists_sanitized_counts_and_status_exposes_last_tick(self):
        self.enable(observe_only=True)
        payload, code = self.sync(tick_result(observe_only=True), now=1_700_000_050)
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(payload["ok"])
        self.assertNotIn("last_tick", payload)
        raw = Store(self.db).config()
        stored = raw[auto_feedback.FEEDBACK_KEY]
        self.assertEqual(stored["schema"], auto_feedback.FEEDBACK_SCHEMA)
        self.assertEqual((stored["at"], stored["outcome"], stored["ok"]), (1_700_000_050, "ok", True))
        self.assertEqual((stored["enabled"], stored["observe_only"], stored["discovered"]), (True, True, 3))
        self.assertEqual(
            {key: stored[key] for key in ("observed", "waiting", "errors", "merged",
                                          "performed", "paused", "skipped", "stopped")},
            {"observed": 1, "waiting": 2, "errors": 2, "merged": 1,
             "performed": 1, "paused": 1, "skipped": 1, "stopped": 1},
        )
        encoded = json.dumps(stored, ensure_ascii=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode("utf-8")), auto_feedback.MAX_FEEDBACK_BYTES)
        for forbidden in (URL1, URL2, "https://", "group/app", SECRET, "TimeoutError", "RuntimeError"):
            self.assertNotIn(forbidden, encoded)
        self.assertEqual(len(stored["profile"]), 16)

        status = self.status()
        self.assertEqual(status["last_tick"], stored)
        self.assertNotIn(auto_feedback.FEEDBACK_KEY, status["config"])
        self.assertEqual(status["config"]["project"], "group/app")

    def test_profile_change_during_tick_rejects_stale_feedback(self):
        self.enable(observe_only=True)
        store = Store(self.db)
        original_scope = store.scope()
        original_profile = auto_feedback.profile_fingerprint(store.config())
        store.configure(observe_only=False, target_branch="release")
        written = auto_feedback.record_tick(
            store,
            tick_result(observe_only=True),
            now=1_700_000_099,
            expected_scope=original_scope,
            expected_profile=original_profile,
        )
        self.assertIsNone(written)
        self.assertIsNone(auto_feedback.read_feedback(store.config()))

    def test_tick_once_records_blocked_and_raised_tick_outcomes(self):
        self.enable()
        blocked = tick_result(ok=False, blocked="incomplete_discovery",
                              events=[{"url": SECRET, "event": "discovery_incomplete"}])
        with mock.patch.object(auto_runtime, "tick", return_value=blocked):
            payload = auto_runtime.tick_once(store_path=self.db, now=123, provider=object())
        self.assertEqual((payload["ok"], payload["exit_code"]), (False, EXIT_BLOCKED))
        last = self.status()["last_tick"]
        self.assertEqual((last["at"], last["outcome"], last["ok"], last["blocked"]),
                         (123, "blocked", False, "incomplete_discovery"))
        self.assertEqual((last["observed"], last["waiting"], last["errors"]), (0, 0, 1))
        self.assertNotIn(SECRET, json.dumps(last))

        with mock.patch.object(auto_runtime, "tick", side_effect=RuntimeError("boom " + SECRET)):
            with self.assertRaises(RuntimeError):
                auto_runtime.tick_once(store_path=self.db, now=456, provider=object())
        failed = self.status()["last_tick"]
        self.assertEqual((failed["at"], failed["outcome"], failed["ok"], failed["blocked"], failed["errors"]),
                         (456, "error", False, None, 1))
        self.assertNotIn(SECRET, json.dumps(Store(self.db).config()[auto_feedback.FEEDBACK_KEY]))

        unsafe = auto_feedback.summarize_tick(
            {"ok": False, "blocked": "https://evil.example/" + SECRET, "events": []},
            {"enabled": True},
            now=10,
        )
        self.assertEqual((unsafe["outcome"], unsafe["blocked"]), ("error", None))
        self.assertEqual(unsafe["errors"], 1)

    def test_feedback_is_scoped_and_reset_when_profile_switches(self):
        self.enable()
        self.sync(tick_result(), now=100)
        self.assertEqual(self.status()["last_tick"]["at"], 100)

        duplicate = self.enable()
        self.assertTrue(duplicate["config"]["enabled"])
        self.assertEqual(self.status()["last_tick"]["at"], 100)

        self.enable(project="group/other")
        cleared = Store(self.db).config()
        self.assertIsNone(cleared.get(auto_feedback.FEEDBACK_KEY))
        self.assertIsNone(self.status()["last_tick"])

        self.sync(tick_result(), now=200)
        self.assertEqual(self.status()["last_tick"]["at"], 200)
        store = Store(self.db)
        store.configure(project="group/third-direct")
        self.assertIsNone(self.status()["last_tick"])
        self.assertIsNotNone(store.config()[auto_feedback.FEEDBACK_KEY])

        self.sync(tick_result(), now=300)
        self.assertEqual(self.status()["last_tick"]["at"], 300)
        self.assertEqual(self.status()["config"]["project"], "group/third-direct")

    def test_corrupt_or_oversized_feedback_is_ignored_and_cleared(self):
        self.enable()
        store = Store(self.db)
        store.configure(**{auto_feedback.FEEDBACK_KEY: {"schema": auto_feedback.FEEDBACK_SCHEMA,
                                                        "profile": "x" * 5000,
                                                        "outcome": "ok"}})
        self.assertIsNone(self.status()["last_tick"])
        self.enable()
        self.assertIsNone(store.config().get(auto_feedback.FEEDBACK_KEY))
        store.configure(**{auto_feedback.FEEDBACK_KEY: "not-a-dict " + SECRET})
        self.assertIsNone(self.status()["last_tick"])


class ListBoundTests(FeedbackCase):
    def test_list_bounds_rows_but_preserves_total_and_omission_signal(self):
        store = Store(self.db)
        store.reconcile([URL1, URL2], 1000)
        small, small_code = auto_runtime.control("list", self.params())
        self.assertEqual(small_code, EXIT_OK)
        self.assertEqual((small["count"], small["returned"], small["omitted"], small["truncated"]),
                         (2, 2, 0, False))
        self.assertEqual([row["url"] for row in small["rows"]], sorted([URL1, URL2]))

        urls = [f"https://gitlab.example/group/app/-/merge_requests/{index}" for index in range(1, 131)]
        store.reconcile(urls, 2000)
        listed, code = auto_runtime.control("list", self.params())
        self.assertEqual(code, EXIT_OK)
        self.assertEqual((listed["count"], listed["returned"], listed["omitted"], listed["truncated"]),
                         (130, 100, 30, True))
        self.assertEqual(len(listed["rows"]), 100)
        self.assertEqual(len({row["url"] for row in listed["rows"]}), 100)

        shown, meta = auto_feedback.bound_rows(list(range(150)), limit=500)
        self.assertEqual((len(shown), meta), (100, {"count": 150, "returned": 100,
                                                    "omitted": 50, "truncated": True}))


class BoundedSummaryTests(unittest.TestCase):
    def test_summary_is_constant_size_for_huge_tick_events(self):
        events = [{"url": f"{URL1}?token={SECRET}", "event": "observed"} for _ in range(5000)]
        events.append({"url": URL2, "event": "waiting", "reason": SECRET})
        config = {"enabled": True, "observe_only": True, "project": "group/app",
                  "host": "gitlab.example.com", "user_id": 7}
        summary = auto_feedback.summarize_tick(
            {"ok": True, "enabled": True, "observe_only": True, "discovered": 10 ** 12,
             "now": float("nan"), "events": events},
            config,
            now=1_700_000_000,
        )
        encoded = json.dumps(summary, ensure_ascii=True, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode("utf-8")), auto_feedback.MAX_FEEDBACK_BYTES)
        self.assertEqual((summary["at"], summary["outcome"], summary["observed"], summary["waiting"],
                          summary["errors"], summary["discovered"]),
                         (1_700_000_000, "ok", 5000, 1, 0, 10 ** 9))
        self.assertNotIn(SECRET, encoded)
        self.assertNotIn("gitlab.example.com", encoded)
        self.assertNotIn("group/app", encoded)

    def test_read_feedback_rejects_wrong_profile_and_extra_fields(self):
        config = {"enabled": True, "host": "h", "project": "p", "target_branch": "main",
                  "observe_only": False, "resolve_discussions": False, "user_id": 7}
        summary = auto_feedback.summarize_tick(tick_result(), config, now=5)
        stored = {"extra": "x" * 3000, **summary}
        self.assertEqual(auto_feedback._bounded_feedback(stored, config)["at"], 5)
        self.assertIsNone(auto_feedback._bounded_feedback(stored, {**config, "project": "other"}))
        self.assertIsNone(auto_feedback._bounded_feedback({**summary, "outcome": "weird"}, config))


if __name__ == "__main__":
    unittest.main()
