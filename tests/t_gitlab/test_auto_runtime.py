"""Offline contract tests for the Windows auto-merge control runtime."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab import auto_runtime  # noqa: E402
from t_gitlab.auto_store import Store  # noqa: E402
from t_gitlab.models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitlabError  # noqa: E402

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
TASK_NAME, TASK_OWNER = auto_runtime.TASK_NAME, auto_runtime.TASK_OWNER
URL1 = "https://gitlab.example/group/app/-/merge_requests/1"
URL2 = "https://gitlab.example/group/app/-/merge_requests/2"
FOREIGN_XML = (
    '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
    "<RegistrationInfo><Author>someone-else</Author>"
    "<Description>Unrelated maintenance job</Description></RegistrationInfo>"
    "<Actions Context=\"Author\"><Exec><Command>C:\\Windows\\System32\\cmd.exe</Command>"
    "<Arguments>/c echo unrelated</Arguments></Exec></Actions></Task>"
)


def make_provider(log):
    class FakeProvider:
        def __init__(self):
            log.append(("init",))

        def user_id(self, host=None):
            log.append(("user_id", host))
            return 7

    return FakeProvider


def make_tick(result, calls):
    def fake_tick(store, provider, now):
        calls.append((store, provider, now))
        return dict(result) if isinstance(result, dict) else result

    return fake_tick


class FakeScheduler:
    def __init__(self):
        self.tasks, self.calls, self.temp_xml_paths = {}, [], []
        self.query_error = self.delete_error = self.create_error = self.create_stored_xml = None
        self.delete_noop = False

    def actions(self):
        return [call[1] for call in self.calls]

    @staticmethod
    def _opt(args, flag):
        return args[args.index(flag) + 1]

    def _done(self, argv, code, out="", err=""):
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr=err)

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        args, action = list(argv[1:]), (argv[1] if len(argv) > 1 else "")
        if action == "/Query":
            if self.query_error is not None:
                return self._done(argv, 5, err=self.query_error)
            xml = self.tasks.get(self._opt(args, "/TN"))
            if xml is None:
                return self._done(argv, 1, err="ERROR: The system cannot find the file specified.")
            return self._done(argv, 0, out=xml)
        if action == "/Create":
            xml_path = self._opt(args, "/XML")
            self.temp_xml_paths.append(xml_path)
            if self.create_error is not None:
                return self._done(argv, 1, err=self.create_error)
            xml = self.create_stored_xml or Path(xml_path).read_text("utf-16")
            self.tasks[self._opt(args, "/TN")] = xml
            return self._done(argv, 0, out="SUCCESS")
        if action == "/Delete":
            if self.delete_error is not None:
                return self._done(argv, 1, err=self.delete_error)
            if not self.delete_noop:
                self.tasks.pop(self._opt(args, "/TN"), None)
            return self._done(argv, 0, out="SUCCESS")
        raise AssertionError(f"unexpected schtasks arguments: {args!r}")


class RuntimeCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp, self.db = Path(temp.name), Path(temp.name) / "auto.sqlite3"
        self.scheduler = FakeScheduler()
        scheduler_patch = mock.patch.object(subprocess, "run", side_effect=self.scheduler.run)
        scheduler_patch.start()
        self.addCleanup(scheduler_patch.stop)
        lp = mock.patch.dict("os.environ", {"T_GITLAB_AUTO_LOCK_DIR":temp.name})
        lp.start(); self.addCleanup(lp.stop)
        self.provider_log = []
        self.ProviderDouble = make_provider(self.provider_log)
        provider_patch = mock.patch.object(auto_runtime, "Provider", self.ProviderDouble)
        provider_patch.start()
        self.addCleanup(provider_patch.stop)

    def params(self, **overrides):
        values = {"store_path": str(self.db), "host": "gitlab.example.com",
                  "project": "group/app", "target_branch": "main", "mode": "lenovo"}
        values.update(overrides)
        return values

    def assert_error(self, payload, code, error_code):
        self.assertEqual((payload["exit_code"], payload["ok"], payload["error"]["code"]),
                         (code, False, error_code))


class TaskDefinitionTests(RuntimeCase):
    def test_build_task_xml_5min_ownership_and_action(self):
        xml_text = auto_runtime.build_task_xml(self.db)
        root, script = ET.fromstring(xml_text), Path(auto_runtime.__file__).resolve()
        self.assertEqual(root.find("t:RegistrationInfo/t:Author", NS).text, TASK_OWNER)
        self.assertIn(TASK_OWNER, root.find("t:RegistrationInfo/t:Description", NS).text)
        self.assertEqual(root.find("t:RegistrationInfo/t:URI", NS).text, f"\\{TASK_NAME}")
        self.assertTrue(auto_runtime._task_owned(xml_text))
        for foreign in (FOREIGN_XML, "", "<Task>", "<Task><Description>other</Description></Task>"):
            self.assertFalse(auto_runtime._task_owned(foreign), foreign)
        self.assertEqual(len(root.find("t:Triggers", NS)), 1)
        node = root.find("t:Triggers/t:TimeTrigger", NS)
        self.assertTrue(node.findtext("t:StartBoundary", namespaces=NS))
        self.assertEqual((node.find("t:Enabled", NS).text,
                          node.find("t:Repetition/t:Interval", NS).text,
                          node.find("t:Repetition/t:StopAtDurationEnd", NS).text),
                         ("true", "PT5M", "false"))
        settings = root.find("t:Settings", NS)
        self.assertEqual(settings.find("t:ExecutionTimeLimit", NS).text, "PT10M")
        self.assertEqual(settings.find("t:RestartOnFailure/t:Count", NS).text, "3")
        exec_node = root.find("t:Actions/t:Exec", NS)
        self.assertEqual(exec_node.find("t:Command", NS).text, str(Path(sys.executable).resolve()))
        self.assertEqual(exec_node.find("t:Arguments", NS).text, f'"{script}" --tick --db "{self.db}"')
        self.assertEqual(exec_node.find("t:WorkingDirectory", NS).text, str(script.parents[2]))

    def test_query_ownership_and_registration_readback_mismatch(self):
        self.scheduler.tasks[TASK_NAME] = FOREIGN_XML
        self.assertEqual(auto_runtime._query_task(), {"exists": True, "owned": False, "xml": FOREIGN_XML})
        self.scheduler.calls.clear()
        with self.assertRaises(TGitlabError) as ctx:
            auto_runtime._ensure_task(self.db)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("task_ownership_conflict", EXIT_INVALID))
        self.assertEqual(self.scheduler.actions(), ["/Query"])
        del self.scheduler.tasks[TASK_NAME]
        self.assertEqual(auto_runtime._query_task(), {"exists": False, "owned": False, "xml": ""})
        self.scheduler.query_error = "ERROR: Access is denied."
        with self.assertRaises(TGitlabError) as query_ctx:
            auto_runtime._query_task()
        self.assertEqual((query_ctx.exception.code, query_ctx.exception.exit_code),
                         ("scheduler_query_failed", EXIT_BLOCKED))
        self.scheduler.query_error, self.scheduler.create_stored_xml = None, FOREIGN_XML
        payload, code = auto_runtime.control("enable", self.params())
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assert_error(payload, EXIT_UNKNOWN, "task_readback_mismatch")
        self.assertEqual((payload["action"], self.scheduler.actions()[-3:]),
                         ("enable", ["/Query", "/Create", "/Query"]))
        self.assertEqual(self.scheduler.tasks[TASK_NAME], FOREIGN_XML)
        self.assertFalse(Store(self.db).config()["enabled"])
        self.assertFalse(Path(self.scheduler.temp_xml_paths[0]).exists())


class EnableDisableTests(RuntimeCase):
    def test_enable_registers_owned_5min_task_and_duplicate_enable_is_noop(self):
        payload, code = auto_runtime.control("enable", self.params())
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(payload["ok"])
        self.assertEqual((payload["schema"], payload["action"], payload["exit_code"], payload["enabled"]),
                         (auto_runtime.SCHEMA_VERSION, "enable", EXIT_OK, True))
        self.assertEqual((payload["user_id"], payload["task"], payload["changed"]),
                         (7, {"name": TASK_NAME, "owned": True, "changed": True}, True))
        self.assertEqual(payload["config"], {
            "enabled": True, "host": "gitlab.example.com", "project": "group/app",
            "target_branch": "main", "observe_only": False, "resolve_discussions": False, "user_id": 7,
        })
        self.assertEqual(self.provider_log, [("init",), ("user_id", "gitlab.example.com")])
        self.assertEqual(self.scheduler.actions(), ["/Query", "/Create", "/Query"])
        self.assertEqual(self.scheduler.calls[1][:2], [auto_runtime._schtasks_exe(), "/Create"])
        self.assertEqual(len(self.scheduler.temp_xml_paths), 1)
        self.assertFalse(Path(self.scheduler.temp_xml_paths[0]).exists())
        stored_xml = self.scheduler.tasks[TASK_NAME]
        self.assertTrue(auto_runtime._task_owned(stored_xml))
        self.assertTrue(auto_runtime._task_matches(stored_xml, auto_runtime.build_task_xml(self.db)))
        root = ET.fromstring(stored_xml)
        self.assertEqual([n.text for n in root.findall(".//t:Repetition/t:Interval", NS)], ["PT5M"])
        self.assertIn(f'"{Path(auto_runtime.__file__).resolve()}" --tick --db "{self.db}"',
                      root.find("t:Actions/t:Exec/t:Arguments", NS).text)
        self.assertEqual(Store(self.db).config(), payload["config"])

        before = len(self.scheduler.calls)
        duplicate, duplicate_code = auto_runtime.control("enable", self.params())
        self.assertEqual(duplicate_code, EXIT_OK)
        self.assertEqual((duplicate["task"], duplicate["changed"], duplicate["config"]),
                         ({"name": TASK_NAME, "owned": True, "changed": False}, False, payload["config"]))
        self.assertEqual(self.provider_log, [("init",), ("user_id", "gitlab.example.com")])
        self.assertEqual(self.scheduler.actions()[before:], ["/Query"])

    def test_foreign_task_refused_for_enable_and_disable(self):
        self.scheduler.tasks[TASK_NAME] = FOREIGN_XML
        payload, code = auto_runtime.control("enable", self.params())
        self.assertEqual(code, EXIT_INVALID)
        self.assert_error(payload, EXIT_INVALID, "task_ownership_conflict")
        self.assertEqual((payload["action"], payload["error"]["details"]),
                         ("enable", {"task_name": TASK_NAME}))
        self.assertEqual((self.provider_log, self.scheduler.actions()), ([], ["/Query"]))
        self.assertEqual(self.scheduler.tasks[TASK_NAME], FOREIGN_XML)
        self.assertFalse(Store(self.db).config()["enabled"])
        self.assertEqual(Store(self.db).config()["project"], "")

        Store(self.db).configure(enabled=True, host="gitlab.example.com",
                                 project="group/app", target_branch="main", user_id=7)
        before = len(self.scheduler.calls)
        disabled, disabled_code = auto_runtime.control("disable", self.params())
        self.assertEqual(disabled_code, EXIT_INVALID)
        self.assert_error(disabled, EXIT_INVALID, "task_ownership_conflict")
        self.assertEqual(self.scheduler.actions()[before:], ["/Query"])
        self.assertEqual(self.scheduler.tasks[TASK_NAME], FOREIGN_XML)
        self.assertFalse(Store(self.db).config()["enabled"])

    def test_disable_persists_false_when_scheduler_delete_fails_then_removes(self):
        auto_runtime.control("enable", self.params())
        stored_task = self.scheduler.tasks[TASK_NAME]
        before = len(self.scheduler.calls)
        self.scheduler.delete_error = "ERROR: Access is denied."
        error_payload, error_code = auto_runtime.control("disable", self.params())
        self.assertEqual(error_code, EXIT_BLOCKED)
        self.assert_error(error_payload, EXIT_BLOCKED, "scheduler_delete_failed")
        self.assertEqual(error_payload["action"], "disable")
        self.assertFalse(Store(self.db).config()["enabled"])
        self.assertEqual(self.scheduler.tasks[TASK_NAME], stored_task)
        self.assertEqual(self.scheduler.actions()[before:], ["/Query", "/Delete"])

        self.scheduler.delete_error = None
        Store(self.db).configure(enabled=True)
        before = len(self.scheduler.calls)
        payload, code = auto_runtime.control("disable", self.params())
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(payload["ok"])
        self.assertEqual((payload["action"], payload["enabled"], payload["config"]["enabled"],
                          payload["task"], payload["changed"]),
                         ("disable", False, False, {"name": TASK_NAME, "removed": True}, True))
        self.assertNotIn(TASK_NAME, self.scheduler.tasks)
        self.assertEqual(self.scheduler.actions()[before:], ["/Query", "/Delete", "/Query"])
        self.assertFalse(Store(self.db).config()["enabled"])


class ControlTests(RuntimeCase):
    def test_status_list_history_exclude_include_use_persistent_store(self):
        store, params = Store(self.db), self.params()
        status, status_code = auto_runtime.control("status", params)
        self.assertEqual(status_code, EXIT_OK)
        self.assertEqual((status["ok"], status["action"], status["enabled"], status["config"]["enabled"]),
                         (True, "status", False, False))
        self.assertEqual(status["task"], {"name": TASK_NAME, "owner": TASK_OWNER})
        store.configure(enabled=True, host="gitlab.example.com", project="group/app",
                        target_branch="main", observe_only=False, resolve_discussions=True, user_id=7)
        enabled_status, enabled_code = auto_runtime.control("status", params)
        self.assertEqual(enabled_code, EXIT_OK)
        self.assertTrue(enabled_status["enabled"])
        self.assertEqual(enabled_status["config"], {
            "enabled": True, "host": "gitlab.example.com", "project": "group/app",
            "target_branch": "main", "observe_only": False, "resolve_discussions": True, "user_id": 7,
        })

        store.reconcile([URL1, URL2], 1000)
        store.update(URL1, status="active", sha="a" * 40)
        listed, list_code = auto_runtime.control("list", params)
        self.assertEqual(list_code, EXIT_OK)
        self.assertEqual((listed["action"], listed["count"], [r["url"] for r in listed["rows"]]),
                         ("list", 2, [URL1, URL2]))
        self.assertEqual((listed["rows"][0]["status"], listed["rows"][0]["sha"]), ("active", "a" * 40))

        store.event(URL1, "first", 100)
        store.event(URL2, "merged", 200)
        history, history_code = auto_runtime.control("history", self.params(limit=1))
        self.assertEqual(history_code, EXIT_OK)
        self.assertEqual((history["action"], history["count"], history["events"]),
                         ("history", 1, history["history"]))
        self.assertEqual((history["history"][0]["url"], history["history"][0]["kind"],
                          history["history"][0]["at"], history["history"][0]["ts"]),
                         (URL2, "merged", 200, 200))
        default_history, default_code = auto_runtime.control("history", params)
        self.assertEqual(default_code, EXIT_OK)
        self.assertEqual([e["url"] for e in default_history["history"]], [URL2, URL1])
        bad_payload, bad_code = auto_runtime.control("history", self.params(limit=True))
        self.assertEqual((bad_code, bad_payload["error"]["code"]), (EXIT_INVALID, "invalid_params"))

        noncanonical = "https://GitLab.Example/group/app/-/merge_requests/1/"
        excluded, exclude_code = auto_runtime.control("exclude", self.params(url=noncanonical))
        self.assertEqual(exclude_code, EXIT_OK)
        self.assertEqual((excluded["action"], excluded["url"], excluded["excluded"]),
                         ("exclude", URL1, True))
        self.assertTrue(excluded["row"]["excluded"])
        self.assertEqual((store.get(URL1)["excluded"], store.get(URL1)["status"], store.get(URL1)["sha"]),
                         (True, "active", "a" * 40))
        self.assertEqual(store.get(URL2)["excluded"], False)
        included, include_code = auto_runtime.control("include", self.params(url=URL1))
        self.assertEqual(include_code, EXIT_OK)
        self.assertEqual((included["action"], included["excluded"], included["row"]["excluded"]),
                         ("include", False, False))
        self.assertFalse(store.get(URL1)["excluded"])
        self.assertEqual(store.get(URL1)["status"], "active")
        bad_payload, bad_code = auto_runtime.control(
            "exclude", self.params(url="http://gitlab.example/group/app/-/merge_requests/1"))
        self.assertEqual((bad_code, bad_payload["error"]["code"]), (EXIT_INVALID, "invalid_params"))
        self.assertFalse(store.get(URL1)["excluded"])

    def test_unpause_resets_only_the_four_non_recoverable_pauses_and_pending(self):
        store = Store(self.db)
        store.configure(enabled=True, host="gitlab.example.com", project="group/app",
                        target_branch="main", observe_only=False, resolve_discussions=True, user_id=7)
        store.reconcile([URL1], 1000)
        noncanonical = "https://GitLab.Example/group/app/-/merge_requests/1/"
        pending = json.dumps({"action": "merge", "sha": "a" * 40, "target_branch": "main",
                              "threads": {}, "at": 1000})
        for reason in ("unexpected_snapshot", "unexpected_state", "unexpected_change", "unknown_pending"):
            with self.subTest(reason=reason):
                store.update(URL1, status="paused", paused_reason=reason, sha="a" * 40,
                             threads='{"t1":"d1"}', all_threads='{"t1":"d1"}', pending=pending)
                payload, code = auto_runtime.control("unpause", self.params(url=noncanonical, now=2000))
                self.assertEqual(code, EXIT_OK, payload)
                self.assertEqual((payload["ok"], payload["action"], payload["url"],
                                  payload["unpaused"], payload["previous_reason"]),
                                 (True, "unpause", URL1, True, reason))
                row = store.get(URL1)
                self.assertEqual((row["status"], row.get("paused_reason"), row["pending"],
                                  row["sha"], row["threads"], row["all_threads"]),
                                 ("new", None, None, None, None, None))
                self.assertEqual(store.history(limit=1)[0]["kind"], "unpaused")

        store.update(URL1, status="paused", paused_reason="sha_changed", pending=None, sha="a" * 40)
        refused, refused_code = auto_runtime.control("unpause", self.params(url=URL1))
        self.assertEqual((refused_code, refused["error"]["code"]), (EXIT_INVALID, "pause_reason_not_resettable"))
        row = store.get(URL1)
        self.assertEqual((row["status"], row["paused_reason"], row["sha"]), ("paused", "sha_changed", "a" * 40))

    def test_sync_mocks_engine_and_provider_and_propagates_exit_code(self):
        calls = []
        tick_result = {"ok": True, "merged": [], "exit_code": EXIT_OK}
        with mock.patch.object(auto_runtime, "tick", make_tick(tick_result, calls)):
            payload, code = auto_runtime.control("sync", self.params(now=1_700_000_000))
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(payload["ok"])
        self.assertEqual((payload["action"], payload["exit_code"], payload["ticked"], payload["result"]),
                         ("sync", EXIT_OK, True, tick_result))
        self.assertEqual(len(calls), 1)
        used_store, used_provider, used_now = calls[0]
        self.assertIsInstance(used_store, Store)
        self.assertEqual(Path(used_store.path), self.db)
        self.assertIsInstance(used_provider, self.ProviderDouble)
        self.assertEqual((used_now, self.provider_log), (1_700_000_000, [("init",)]))
        for result, expected_code in (({"ok": True, "exit_code": EXIT_UNKNOWN}, EXIT_UNKNOWN),
                                      ({"ok": False, "exit_code": EXIT_OK}, EXIT_BLOCKED)):
            with mock.patch.object(auto_runtime, "tick", make_tick(result, calls)):
                failed, failed_code = auto_runtime.control("sync", self.params(now=10))
            self.assertEqual(failed_code, expected_code)
            self.assertEqual((failed["ok"], failed["exit_code"], failed["result"]),
                             (False, expected_code, result))

        with mock.patch.object(auto_runtime, "tick", None):
            engine_payload, engine_code = auto_runtime.control("sync", self.params())
        self.assertEqual((engine_code, engine_payload["error"]["code"]), (EXIT_BLOCKED, "engine_unavailable"))
        with mock.patch.object(auto_runtime, "tick", make_tick(tick_result, calls)):
            with mock.patch.object(auto_runtime, "Provider", None):
                provider_payload, provider_code = auto_runtime.control("sync", self.params())
        self.assertEqual((provider_code, provider_payload["error"]["code"]), (EXIT_BLOCKED, "provider_unavailable"))

    def test_tick_once_and_main_entrypoint_use_local_store_and_provider(self):
        calls, tick_result = [], {"ok": True, "exit_code": EXIT_OK, "note": "fake"}
        explicit_provider = object()
        with mock.patch.object(auto_runtime, "tick", make_tick(tick_result, calls)):
            payload = auto_runtime.tick_once(store_path=self.db, now=12_345, provider=explicit_provider)
        self.assertTrue(payload["ok"])
        self.assertEqual((payload["action"], payload["exit_code"], payload["ticked"], payload["result"]),
                         ("tick", EXIT_OK, True, tick_result))
        used_store, used_provider, used_now = calls[0]
        self.assertIsInstance(used_store, Store)
        self.assertEqual(Path(used_store.path), self.db)
        self.assertIs(used_provider, explicit_provider)
        self.assertEqual((used_now, self.provider_log), (12_345, []))

        calls.clear()
        with mock.patch.object(auto_runtime, "tick", make_tick(tick_result, calls)):
            default_payload = auto_runtime.tick_once(store_path=self.db, now=777)
        self.assertTrue(default_payload["ok"])
        self.assertIsInstance(calls[0][1], self.ProviderDouble)
        self.assertEqual((calls[0][2], self.provider_log), (777, [("init",)]))
        with mock.patch.object(auto_runtime, "tick", make_tick({"ok": True, "exit_code": EXIT_UNKNOWN}, [])):
            nonzero = auto_runtime.tick_once(store_path=self.db, now=1)
        self.assertEqual((nonzero["exit_code"], nonzero["ok"]), (EXIT_UNKNOWN, False))

        with mock.patch.object(auto_runtime, "tick", make_tick(tick_result, [])), \
                mock.patch.object(auto_runtime, "Provider", self.ProviderDouble):
            buf = io.StringIO()
            with redirect_stdout(buf):
                main_code = auto_runtime._main(["--tick", "--db", str(self.db)])
            self.assertEqual(main_code, EXIT_OK)
            printed = json.loads(buf.getvalue().strip())
            self.assertEqual((printed["schema"], printed["ok"], printed["action"],
                              printed["exit_code"], printed["ticked"], printed["result"]),
                             (auto_runtime.SCHEMA_VERSION, True, "tick", EXIT_OK, True, tick_result))


if __name__ == "__main__":
    unittest.main()
