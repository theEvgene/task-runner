"""Windows Task Scheduler helpers for the Lenovo auto-merge runtime.

This module owns the task XML and the low-level ``schtasks.exe`` calls.  The
runtime supplies the executable and subprocess runner so existing test patch
points remain on ``auto_runtime``.
"""
from __future__ import annotations

import codecs
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

from .models import EXIT_BLOCKED, EXIT_INVALID, EXIT_UNKNOWN, TGitlabError

TASK_NAME = "t-gitlab-auto-merge"
TASK_OWNER = "t-gitlab-auto-merge-runtime/1"
TASK_INTERVAL = "PT5M"
TASK_VERSION = "1.4"
TASK_START = "2026-01-01T00:00:00"
TASK_TIMEOUT = 20

_MISSING_TASK_LINE_RE = re.compile(
    r'^(?:(?:error|ошибка):\s*)?(?:'
    r'(?:the system\s+)?cannot find the (?:file|path) specified'
    r'|the specified task name\s+"[^"]*"\s+does not exist(?:\s+in the system)?'
    r'|the specified task does not exist(?:\s+in the system)?'
    r'|task not found'
    r'|(?:системе\s+)?(?:не (?:удается|удаётся|удалось|может) найти|не найден)\s+указанный\s+(?:файл|путь)'
    r'|указанное имя задачи\s+"[^"]*"\s+не существует(?:\s+в системе)?'
    r'|(?:указанная\s+)?задача не (?:существует|найдена)(?:\s+в системе)?'
    r')\.?$'
)


def _is_missing_task_output(output: str) -> bool:
    if not output:
        return False
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return bool(lines) and all(_MISSING_TASK_LINE_RE.fullmatch(line) for line in lines)


def _error(
    code: str,
    message: str,
    *,
    exit_code: int = EXIT_INVALID,
    details: dict[str, Any] | None = None,
) -> TGitlabError:
    return TGitlabError(code, message, exit_code=exit_code, details=details or {})


_BOM_DECODES = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
_CONSOLE_DECODES = ("oem", "mbcs")


def _decode_bytes(value: bytes) -> str:
    """Decode ``schtasks`` console/XML output byte-safely.

    ``schtasks`` writes redirected XML and console text as UTF-16 (usually
    UTF-16 LE with a BOM) or, on older hosts, in the console OEM/ANSI code
    page.  Decode strictly in that order instead of blind UTF-8 with
    ``replace`` so localized error text is never silently corrupted.
    """
    for bom, encoding in _BOM_DECODES:
        if value.startswith(bom):
            return value.decode(encoding)
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is not None:
        if "\x00" not in text:
            return text
        try:  # BOM-less UTF-16 LE output decodes as UTF-8 with NUL bytes.
            return value.decode("utf-16-le")
        except UnicodeDecodeError:
            return text
    for encoding in _CONSOLE_DECODES:
        try:
            return value.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return value.decode("utf-8", "replace")


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return _decode_bytes(value)
    if isinstance(value, bytearray):
        return _decode_bytes(bytes(value))
    return str(value)


def proc_text(proc: Any) -> str:
    return f"{_decode(getattr(proc, 'stdout', ''))}\n{_decode(getattr(proc, 'stderr', ''))}".strip()


def xml_text(proc: Any) -> str:
    return _decode(getattr(proc, "stdout", ""))


def run_schtasks(args: list[str], *, exe: str, runner: Callable[..., Any]) -> Any:
    try:
        return runner(
            [exe, *args],
            capture_output=True,
            check=False,
            timeout=TASK_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _error(
            "scheduler_unavailable",
            f"Windows Task Scheduler call failed: {exc}",
            exit_code=EXIT_BLOCKED,
        ) from exc


def task_user() -> str:
    import getpass

    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USERNAME") or "SYSTEM"


def _esc(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def build_task_xml(
    store_path: Path | str,
    *,
    script_path: Path | str,
    python_exe: str,
    user: str | None = None,
) -> str:
    """Return the owned, reboot-persistent single 5-minute TimeTrigger task."""
    db_path = Path(store_path).resolve()
    script = Path(script_path).resolve()
    root = script.parents[2]
    executable = str(python_exe)
    arguments = f'"{script}" --tick --db "{db_path}"'
    principal_user = user if user is not None else task_user()
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="{TASK_VERSION}" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<RegistrationInfo>"
        f"<Author>{TASK_OWNER}</Author>"
        f"<Description>{TASK_OWNER}</Description>"
        f"<URI>\\{TASK_NAME}</URI>"
        "</RegistrationInfo>"
        "<Triggers><TimeTrigger>"
        f"<Repetition><Interval>{TASK_INTERVAL}</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>"
        f"<StartBoundary>{TASK_START}</StartBoundary>"
        "<Enabled>true</Enabled>"
        "</TimeTrigger></Triggers>"
        '<Principals><Principal id="Author">'
        f"<UserId>{_esc(principal_user)}</UserId><LogonType>InteractiveToken</LogonType>"
        "<RunLevel>LeastPrivilege</RunLevel>"
        "</Principal></Principals>"
        "<Settings>"
        "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>"
        "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>"
        "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>"
        "<AllowHardTerminate>true</AllowHardTerminate>"
        "<StartWhenAvailable>true</StartWhenAvailable>"
        "<RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>"
        "<IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>"
        "<AllowStartOnDemand>true</AllowStartOnDemand><Enabled>true</Enabled><Hidden>false</Hidden>"
        "<RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun>"
        "<ExecutionTimeLimit>PT10M</ExecutionTimeLimit><Priority>7</Priority>"
        "<RestartOnFailure><Interval>PT5M</Interval><Count>3</Count></RestartOnFailure>"
        "</Settings>"
        '<Actions Context="Author"><Exec>'
        f"<Command>{_esc(executable)}</Command><Arguments>{_esc(arguments)}</Arguments>"
        f"<WorkingDirectory>{_esc(str(root))}</WorkingDirectory>"
        "</Exec></Actions></Task>\n"
    )


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def _children(node: ET.Element, local: str | None = None) -> list[ET.Element]:
    return [
        child
        for child in list(node)
        if local is None or _local(child.tag) == local
    ]


def _child(node: ET.Element, local: str) -> ET.Element | None:
    for child in list(node):
        if _local(child.tag) == local:
            return child
    return None


def _text(node: ET.Element | None) -> str:
    return ((node.text or "") if node is not None else "").strip()


def _find_local_text(root: ET.Element, local: str) -> str:
    for node in root.iter():
        if _local(node.tag) == local:
            return _text(node)
    return ""


def task_owned(value: str) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        root = ET.fromstring(value)
    except ET.ParseError:
        return False
    author = _find_local_text(root, "Author")
    description = _find_local_text(root, "Description")
    # Exact ownership marker only: a foreign task whose author or description
    # merely contains the owner token must never count as owned.
    return author == TASK_OWNER or description == TASK_OWNER


def _text_equal(actual: str, expected: str) -> bool:
    a, e = actual.strip(), expected.strip()
    if a == e:
        return True
    if e.lower() in ("true", "false") or a.lower() in ("true", "false"):
        return a.lower() == e.lower()
    return False


# RegistrationInfo/Author is rewritten to the registering account by
# schtasks on readback; tolerate only this benign normalization here.
# Ownership itself stays exact via task_owned().
_BENIGN_READBACK_TAGS = frozenset({"author"})
_SID_RE = re.compile(r"^S-1-\d+(?:-\d+)+$")
# Windows Task Scheduler omits elements whose values equal the XML schema
# defaults on `/Query /XML` readback.  When present, they must still match.
_WINDOWS_SCHEMA_DEFAULTS: dict[str, str] = {
    "Enabled": "true",
    "StopAtDurationEnd": "false",
    "RunLevel": "LeastPrivilege",
    "AllowHardTerminate": "true",
    "RunOnlyIfNetworkAvailable": "false",
    "AllowStartOnDemand": "true",
    "Hidden": "false",
    "RunOnlyIfIdle": "false",
    "WakeToRun": "false",
    "Priority": "7",
}


def _is_windows_default(node: ET.Element) -> bool:
    if list(node) or node.attrib:
        return False
    default = _WINDOWS_SCHEMA_DEFAULTS.get(_local(node.tag))
    return default is not None and _text_equal(_text(node), default)


def _userid_matches(actual: str, expected: str) -> bool:
    if _text_equal(actual, expected):
        return True
    return bool(_SID_RE.fullmatch(actual.strip()))


def _expected_subset(actual: ET.Element, expected: ET.Element) -> bool:
    actual_tag, expected_tag = _local(actual.tag), _local(expected.tag)
    if actual_tag != expected_tag and not (
        actual_tag.lower() == expected_tag.lower()
        and expected_tag.lower() in _BENIGN_READBACK_TAGS
    ):
        return False
    actual_attrs = {_local(key): value for key, value in actual.attrib.items()}
    for key, value in expected.attrib.items():
        if actual_attrs.get(_local(key)) != value:
            return False
    expected_text = _text(expected)
    if expected_text and _local(expected.tag).lower() not in _BENIGN_READBACK_TAGS:
        if expected_tag == "UserId":
            if not _userid_matches(_text(actual), expected_text):
                return False
        elif not _text_equal(_text(actual), expected_text):
            return False
    unused = list(actual)
    for wanted in list(expected):
        wanted_tag = _local(wanted.tag)
        for index, candidate in enumerate(unused):
            if _expected_subset(candidate, wanted):
                del unused[index]
                break
        else:
            if _is_windows_default(wanted) and not any(
                _local(candidate.tag) == wanted_tag for candidate in unused
            ):
                continue
            return False
    return True


def _trigger_matches(actual_trigger: ET.Element, desired_trigger: ET.Element) -> bool:
    actual_tags = {_local(child.tag) for child in list(actual_trigger)}
    desired_tags = {_local(child.tag) for child in list(desired_trigger)}
    if not actual_tags.issubset(desired_tags):
        return False
    missing = desired_tags - actual_tags
    for tag in missing:
        wanted = _child(desired_trigger, tag)
        if wanted is None or not _is_windows_default(wanted):
            return False
    # An omitted Repetition/Duration means "repeat indefinitely".  A finite
    # Duration (with the fixed start in the past) silently expires the task.
    for repetition in _children(actual_trigger, "Repetition"):
        if _child(repetition, "Duration") is not None:
            return False
    return _expected_subset(actual_trigger, desired_trigger)


def task_matches(xml_value: str, desired_xml: str) -> bool:
    """Verify an existing owned task has the desired schedule, user, and action."""
    if not task_owned(xml_value):
        return False
    try:
        existing_root = ET.fromstring(xml_value)
        desired_root = ET.fromstring(desired_xml)
    except (ET.ParseError, TypeError):
        return False
    if _local(existing_root.tag) != "Task" or _local(desired_root.tag) != "Task":
        return False

    existing_triggers = _child(existing_root, "Triggers")
    desired_triggers = _child(desired_root, "Triggers")
    if existing_triggers is None or desired_triggers is None:
        return False
    existing_trigger_list = list(existing_triggers)
    desired_trigger_list = list(desired_triggers)
    if len(existing_trigger_list) != 1 or len(desired_trigger_list) != 1:
        return False
    if _local(existing_trigger_list[0].tag) != "TimeTrigger":
        return False
    if not _trigger_matches(existing_trigger_list[0], desired_trigger_list[0]):
        return False

    existing_principals = _child(existing_root, "Principals")
    desired_principals = _child(desired_root, "Principals")
    if existing_principals is None or desired_principals is None:
        return False
    existing_principal_list = list(existing_principals)
    desired_principal_list = list(desired_principals)
    if len(existing_principal_list) != 1 or len(desired_principal_list) != 1:
        return False
    if not _expected_subset(existing_principal_list[0], desired_principal_list[0]):
        return False

    existing_actions = _child(existing_root, "Actions")
    desired_actions = _child(desired_root, "Actions")
    if existing_actions is None or desired_actions is None:
        return False
    existing_action_list = list(existing_actions)
    desired_action_list = list(desired_actions)
    if len(existing_action_list) != 1 or len(desired_action_list) != 1:
        return False
    if _local(existing_action_list[0].tag) != "Exec":
        return False
    if not _expected_subset(existing_action_list[0], desired_action_list[0]):
        return False

    for section in ("RegistrationInfo", "Settings"):
        existing_section = _child(existing_root, section)
        desired_section = _child(desired_root, section)
        if existing_section is None or desired_section is None:
            return False
        if not _expected_subset(existing_section, desired_section):
            return False
    return True


def query_task(run: Callable[[list[str]], Any]) -> dict[str, Any]:
    proc = run(["/Query", "/TN", TASK_NAME, "/XML"])
    returncode = getattr(proc, "returncode", 1)
    if returncode == 0:
        value = xml_text(proc)
        return {"exists": True, "owned": task_owned(value), "xml": value}
    output = proc_text(proc).lower()
    if returncode == 1 and _is_missing_task_output(output):
        return {"exists": False, "owned": False, "xml": ""}
    raise _error(
        "scheduler_query_failed",
        "Could not verify the scheduled auto-merge task state",
        exit_code=EXIT_BLOCKED,
        details={"returncode": returncode, "output": proc_text(proc)[:300]},
    )


def register_task(xml_value: str, run: Callable[[list[str]], Any]) -> None:
    handle, name = tempfile.mkstemp(prefix=".t-gitlab-auto-task-", suffix=".xml")
    try:
        with os.fdopen(handle, "w", encoding="utf-16", newline="\n") as stream:
            stream.write(xml_value)
        proc = run(["/Create", "/TN", TASK_NAME, "/XML", name, "/F"])
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
    if getattr(proc, "returncode", 1) != 0:
        raise _error(
            "scheduler_register_failed",
            "Could not register the scheduled auto-merge task",
            exit_code=EXIT_BLOCKED,
            details={"output": proc_text(proc)[:300]},
        )


def remove_task(run: Callable[[list[str]], Any]) -> None:
    proc = run(["/Delete", "/TN", TASK_NAME, "/F"])
    if getattr(proc, "returncode", 1) == 0:
        return
    output = proc_text(proc).lower()
    if _is_missing_task_output(output):
        return
    raise _error(
        "scheduler_delete_failed",
        "Could not remove the scheduled auto-merge task",
        exit_code=EXIT_BLOCKED,
        details={"output": proc_text(proc)[:300]},
    )
