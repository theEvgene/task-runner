"""Canonical archived fleet answers from fixed saved reports."""
from functools import lru_cache
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUITES = ("argv", "holdout")
ARMS = ("before", "after")
STATUSES = frozenset((
    "pass", "wrong", "operation", "arguments", "format",
    "incomplete", "unexpected_tool",
))


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate key")
        obj[key] = value
    return obj


def _constant(_value):
    raise ValueError("non-finite number")


def _load(path):
    text = path.read_text(encoding="utf-8-sig")
    return json.loads(
        text, object_pairs_hook=_unique, parse_constant=_constant)


def valid_answer(value):
    return (isinstance(value, list) and bool(value)
            and all(isinstance(token, str) and token for token in value))


@lru_cache(maxsize=1)
def _saved_answers():
    result = {}
    for suite in SUITES:
        for arm in ARMS:
            report = _load(HERE / f"{suite}-{arm}.json")
            rows = report.get("results") if isinstance(report, dict) else None
            if not isinstance(rows, list):
                raise ValueError("invalid saved report")
            projected = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("invalid saved report")
                case_id = row.get("id")
                status = row.get("status")
                answers = row.get("answers")
                if (not isinstance(case_id, str) or not case_id
                        or case_id in projected
                        or not isinstance(status, str) or status not in STATUSES
                        or not isinstance(answers, list) or len(answers) != 1
                        or not isinstance(answers[0], str)):
                    raise ValueError("invalid saved report")
                try:
                    answer = json.loads(
                        answers[0], object_pairs_hook=_unique,
                        parse_constant=_constant)
                except (ValueError, TypeError):
                    raise ValueError("invalid saved report") from None
                if not valid_answer(answer):
                    raise ValueError("invalid saved report")
                projected[case_id] = {
                    "status": status,
                    "answer": answer,
                }
            result[(suite, arm)] = projected
    return result


def saved_answers():
    return _saved_answers()


FORBIDDEN_FLAGS = {
    "jira-compact": frozenset(("--compact",)),
    "lan-timeout": frozenset(("--timeout-seconds", "--artifact")),
}


@lru_cache(maxsize=1)
def _fixtures():
    rows = {}
    for suite in SUITES:
        data = _load(HERE / f"{suite}.json")
        if not isinstance(data, list):
            raise ValueError("invalid fixture")
        seen = set()
        for row in data:
            if not isinstance(row, list) or len(row) != 5:
                raise ValueError("invalid fixture")
            case_id, _source, _request, _help, argv = row
            if (not isinstance(case_id, str) or not case_id
                    or case_id in seen or not valid_answer(argv)):
                raise ValueError("invalid fixture")
            seen.add(case_id)
            rows[(suite, case_id)] = argv
    return rows


def _flags(argv):
    return {token for token in argv[2::2]
            if isinstance(token, str) and token.startswith("--")}


def trusted_diagnostics(kind, suite, case_id, arm):
    try:
        forbidden = FORBIDDEN_FLAGS[kind]
        expected = _fixtures()[(suite, case_id)]
        answer = _saved_answers()[(suite, arm)][case_id]["answer"]
        flags = _flags(answer)
        expected_flags = _flags(expected)
        return {
            "unexpected_flags": sorted(flags & forbidden),
            "missing_flags": sorted(expected_flags - flags),
        }
    except (KeyError, OSError, UnicodeError, ValueError, TypeError):
        return None


def trusted_answer(suite, case_id, arm):
    try:
        return _saved_answers()[(suite, arm)][case_id]["answer"]
    except (KeyError, OSError, UnicodeError, ValueError, TypeError):
        return None


def trusted_arm_ok(suite, case_id, arm_name, kind, arm, require):
    answer = arm.get("answer")
    if answer is not None and (
            not valid_answer(answer)
            or answer != trusted_answer(suite, case_id, arm_name)):
        return False
    diag = trusted_diagnostics(kind, suite, case_id, arm_name)
    if diag is None:
        return False
    for field in ("unexpected_flags", "missing_flags"):
        if field in arm:
            if arm[field] != diag[field]:
                return False
        elif require:
            return False
    return True


def confirmed_answers_valid(suite, case_id, before, after):
    try:
        saved = _saved_answers()
        for arm_name, arm in (("before", before), ("after", after)):
            rows = saved.get((suite, arm_name))
            fixed = rows.get(case_id) if rows is not None else None
            if (fixed is None
                    or arm.get("saved_status") != fixed["status"]
                    or not valid_answer(arm.get("answer"))
                    or arm.get("answer") != fixed["answer"]):
                return False
    except (OSError, UnicodeError, ValueError, TypeError):
        return False
    return True
