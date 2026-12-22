"""Offline contract tests for Windows auto-merge task registration and enable/disable controls."""

from __future__ import annotations

import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

try:
    from test_auto_runtime import (
        FOREIGN_XML,
        NS,
        TASK_NAME,
        TASK_OWNER,
        RuntimeCase,
        auto_runtime,
    )
except ImportError:  # pragma: no cover - package execution path
    from tests.t_gitlab.test_auto_runtime import (
        FOREIGN_XML,
        NS,
        TASK_NAME,
        TASK_OWNER,
        RuntimeCase,
        auto_runtime,
    )

from t_gitlab.auto_store import Store  # noqa: E402
from t_gitlab.models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitlabError  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
