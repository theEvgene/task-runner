"""Offline contract tests for Windows scheduler XML readback and ownership.

All subprocess calls are mocked through injected fake runners; nothing here
touches a live ``schtasks.exe``.
"""

from __future__ import annotations

import codecs
import sys
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab import auto_scheduler  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402

TASK_OWNER = auto_scheduler.TASK_OWNER
XMLNS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
RU_MISSING = "ОШИБКА: Указанная задача не существует."
RU_NOT_FOUND = "ОШИБКА: Не найден указанный файл."
RU_UNABLE = "ОШИБКА: Не удалось найти указанный файл."

CYRILLIC_OWNED_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    f'<Task version="1.4" xmlns="{XMLNS}">'
    f"<RegistrationInfo><Author>{TASK_OWNER}</Author>"
    "<Description>Автоматическое слияние: ветка main</Description>"
    "</RegistrationInfo>"
    '<Actions Context="Author"><Exec><Command>C:\\Windows\\py.exe</Command>'
    "<Arguments>--tick</Arguments></Exec></Actions></Task>"
)


def task_xml(author=TASK_OWNER, description=None):
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<Task version="1.4" xmlns="{XMLNS}">',
        "<RegistrationInfo>",
        f"<Author>{author}</Author>",
    ]
    if description is not None:
        parts.append(f"<Description>{description}</Description>")
    parts.append("</RegistrationInfo></Task>")
    return "".join(parts)


def utf16le(text: str) -> bytes:
    return codecs.BOM_UTF16_LE + text.encode("utf-16-le")


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Utf16ReadbackTests(unittest.TestCase):
    def test_xml_text_decodes_utf16le_bom_output_with_cyrillic(self):
        proc = FakeProc(0, stdout=utf16le(CYRILLIC_OWNED_XML))
        self.assertEqual(auto_scheduler.xml_text(proc), CYRILLIC_OWNED_XML)

    def test_query_task_reads_utf16le_owned_cyrillic_xml(self):
        proc = FakeProc(0, stdout=utf16le(CYRILLIC_OWNED_XML))
        state = auto_scheduler.query_task(lambda args: proc)
        self.assertEqual(state, {"exists": True, "owned": True, "xml": CYRILLIC_OWNED_XML})

    def test_query_task_reads_utf16le_cyrillic_missing_wording(self):
        for text in (RU_MISSING, RU_NOT_FOUND, RU_UNABLE):
            with self.subTest(text=text):
                proc = FakeProc(1, stdout=utf16le(text))
                state = auto_scheduler.query_task(lambda args: proc)
                self.assertEqual(state, {"exists": False, "owned": False, "xml": ""})

    def test_query_task_reads_utf16le_cyrillic_missing_wording_on_stderr(self):
        proc = FakeProc(1, stderr=utf16le(RU_NOT_FOUND))
        state = auto_scheduler.query_task(lambda args: proc)
        self.assertEqual(state, {"exists": False, "owned": False, "xml": ""})

    def test_remove_task_accepts_utf16le_cyrillic_missing_wording(self):
        proc = FakeProc(1, stderr=utf16le(RU_MISSING))
        self.assertIsNone(auto_scheduler.remove_task(lambda args: proc))

    def test_proc_text_decodes_utf16le_cyrillic_error(self):
        proc = FakeProc(2, stderr=utf16le("Отказано в доступе."))
        self.assertEqual(auto_scheduler.proc_text(proc), "Отказано в доступе.")


class RussianMissingWordingTests(unittest.TestCase):
    def test_query_task_treats_russian_missing_wording_as_absent(self):
        for text in (RU_MISSING, RU_NOT_FOUND, RU_UNABLE):
            with self.subTest(text=text):
                state = auto_scheduler.query_task(lambda args: FakeProc(1, stdout=text))
                self.assertEqual(state, {"exists": False, "owned": False, "xml": ""})

    def test_remove_task_tolerates_russian_missing_wording(self):
        for text in (RU_MISSING, RU_NOT_FOUND, RU_UNABLE):
            with self.subTest(text=text):
                proc = FakeProc(1, stdout=text, stderr=text)
                self.assertIsNone(auto_scheduler.remove_task(lambda args: proc))


class OwnershipMarkerTests(unittest.TestCase):
    def test_exact_owner_marker_is_owned(self):
        self.assertTrue(auto_scheduler.task_owned(task_xml()))

    def test_built_task_xml_is_owned(self):
        xml_value = auto_scheduler.build_task_xml(
            REPO_ROOT / "state" / "auto.sqlite3",
            script_path=REPO_ROOT / "scripts" / "t_gitlab" / "auto_runtime.py",
            python_exe=sys.executable,
            user="runner",
        )
        self.assertTrue(auto_scheduler.task_owned(xml_value))

    def test_foreign_author_substring_marker_refused(self):
        for author in (f"evil-{TASK_OWNER}", f"{TASK_OWNER}-forged",
                       f"до {TASK_OWNER} после"):
            with self.subTest(author=author):
                self.assertFalse(auto_scheduler.task_owned(task_xml(author=author)))

    def test_foreign_description_substring_marker_refused(self):
        for description in (f"{TASK_OWNER}: подделка", f"копия {TASK_OWNER} доверия"):
            with self.subTest(description=description):
                forged = task_xml(author="someone-else", description=description)
                self.assertFalse(auto_scheduler.task_owned(forged), forged)

    def test_query_task_refuses_foreign_substring_ownership_readback(self):
        forged = task_xml(author=f"attacker.{TASK_OWNER}")
        state = auto_scheduler.query_task(lambda args: FakeProc(0, stdout=forged))
        self.assertEqual(state, {"exists": True, "owned": False, "xml": forged})


class AbsoluteDbPathTests(unittest.TestCase):
    def _arguments(self, store_path) -> str:
        xml_value = auto_scheduler.build_task_xml(
            store_path,
            script_path=REPO_ROOT / "scripts" / "t_gitlab" / "auto_runtime.py",
            python_exe=sys.executable,
            user="runner",
        )
        for node in ET.fromstring(xml_value).iter():
            if node.tag.rsplit("}", 1)[-1] == "Arguments":
                return node.text or ""
        self.fail("Arguments element missing from task XML")

    def test_relative_store_path_becomes_absolute_db_argument(self):
        arguments = self._arguments("relative/state/auto.sqlite3")
        marker = '--db "'
        start = arguments.index(marker) + len(marker)
        db_path = Path(arguments[start:arguments.index('"', start)])
        self.assertTrue(db_path.is_absolute(), db_path)
        self.assertEqual(db_path, Path("relative/state/auto.sqlite3").resolve())

    def test_absolute_store_path_is_preserved(self):
        db = REPO_ROOT / "state" / "auto.sqlite3"
        self.assertIn(f'--db "{db}"', self._arguments(db))


class RegisterReadbackTests(unittest.TestCase):
    def test_register_task_writes_utf16_xml_and_cleans_temp_file(self):
        seen = {}

        def run(args):
            self.assertEqual(args[:3], ["/Create", "/TN", auto_scheduler.TASK_NAME])
            xml_path = Path(args[args.index("/XML") + 1])
            seen["path"] = xml_path
            seen["raw"] = xml_path.read_bytes()
            seen["xml"] = xml_path.read_text(encoding="utf-16")
            return FakeProc(0, stdout="SUCCESS")

        auto_scheduler.register_task(CYRILLIC_OWNED_XML, run)
        self.assertTrue(seen["raw"].startswith((b"\xff\xfe", b"\xfe\xff")))
        self.assertEqual(seen["xml"], CYRILLIC_OWNED_XML)
        self.assertTrue(auto_scheduler.task_owned(seen["xml"]))
        self.assertFalse(seen["path"].exists(), "temp XML file must be removed")
        self.assertTrue(built_task_xml().startswith('<?xml version="1.0" encoding="UTF-16"?>\n'))


def built_task_xml() -> str:
    return auto_scheduler.build_task_xml(
        REPO_ROOT / "state" / "auto.sqlite3",
        script_path=REPO_ROOT / "scripts" / "t_gitlab" / "auto_runtime.py",
        python_exe=sys.executable,
        user="runner",
    )


class SchedulerFailureNotMissingTests(unittest.TestCase):
    STUB_FAILURES = (
        "Не удалось подключиться к службе планировщика заданий.",
        "ERROR: The network path was not found.",
        "ERROR: The specified service does not exist as an installed service.",
        "ERROR: The specified task name is invalid.",
        "ОШИБКА: Указанное имя задачи недопустимо.",
        'ERROR: The specified task name "t-gitlab-auto-merge" does not exist or is invalid.',
        "ERROR: Task Scheduler service unavailable. Task not found or access denied.",
    )

    def test_query_task_does_not_treat_service_failure_as_absent(self):
        for failure in self.STUB_FAILURES:
            with self.subTest(failure=failure):
                proc = FakeProc(1, stdout=failure, stderr=failure)
                with self.assertRaises(TGitlabError) as caught:
                    auto_scheduler.query_task(lambda args: proc)
                self.assertEqual(caught.exception.code, "scheduler_query_failed")

    def test_remove_task_does_not_tolerate_service_failure(self):
        for failure in self.STUB_FAILURES:
            with self.subTest(failure=failure):
                proc = FakeProc(1, stdout=failure, stderr=failure)
                with self.assertRaises(TGitlabError) as caught:
                    auto_scheduler.remove_task(lambda args: proc)
                self.assertEqual(caught.exception.code, "scheduler_delete_failed")


class FiniteRepetitionDurationTests(unittest.TestCase):
    def test_finite_duration_in_repetition_is_rejected(self):
        desired = built_task_xml()
        self.assertTrue(auto_scheduler.task_matches(desired, desired))
        modified = desired.replace(
            "</Interval>", "</Interval><Duration>PT1H</Duration>", 1
        )
        self.assertIn("<Duration>PT1H</Duration>", modified)
        self.assertFalse(auto_scheduler.task_matches(modified, desired))


class AuthorReadbackExemptionTests(unittest.TestCase):
    def test_rewritten_author_with_intact_description_still_matches(self):
        desired = built_task_xml()
        modified = desired.replace(
            f"<Author>{TASK_OWNER}</Author>", "<Author>DOMAIN_user</Author>", 1
        )
        self.assertNotEqual(modified, desired)
        self.assertTrue(auto_scheduler.task_owned(modified))
        self.assertTrue(auto_scheduler.task_matches(modified, desired))


class WindowsReadbackNormalizationTests(unittest.TestCase):
    def test_sid_userid_and_omitted_schema_defaults_match(self):
        desired = built_task_xml()
        readback = (
            desired.replace("<UserId>runner</UserId>", "<UserId>S-1-5-21-100-200-300-1001</UserId>", 1)
            .replace("<RunLevel>LeastPrivilege</RunLevel>", "")
            .replace("<StopAtDurationEnd>false</StopAtDurationEnd>", "")
            .replace("<Enabled>true</Enabled>", "")
            .replace("<AllowHardTerminate>true</AllowHardTerminate>", "")
            .replace("<RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>", "")
            .replace("<AllowStartOnDemand>true</AllowStartOnDemand>", "")
            .replace("<Hidden>false</Hidden>", "")
            .replace("<RunOnlyIfIdle>false</RunOnlyIfIdle>", "")
            .replace("<WakeToRun>false</WakeToRun>", "")
            .replace("<Priority>7</Priority>", "")
        )
        self.assertTrue(auto_scheduler.task_matches(readback, desired))
        disabled = readback.replace("</TimeTrigger>", "<Enabled>false</Enabled></TimeTrigger>", 1)
        self.assertFalse(auto_scheduler.task_matches(disabled, desired))


if __name__ == "__main__":
    unittest.main()
