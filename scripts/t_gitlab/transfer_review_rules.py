"""Classification, content safety rules, table and summary rendering for transfer-review."""

from __future__ import annotations

import re
from typing import Any

ACTION_LABELS = {
    "transfer_verbatim": "Перенести дословно",
    "rewrite_and_transfer": "Исправить и перенести",
    "exclude": "Исключить",
    "leave_pending": "Оставить на рассмотрении",
    "already_published": "Уже опубликован, пропустить",
}
_SUMMARY_LABELS = ("Согласовано", "Опубликовано", "Подтверждено", "Ожидают повтора", "Дубликатов")

_GITHUB_LINK_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9.-])(?:https?://)?(?:[A-Za-z0-9-]+\.)*"
    r"(?:github\.com|githubusercontent\.com|github\.io)(?:[/?#][^\s)>\]]*)?"
)
_AGENT_PATTERNS = tuple(
    re.compile(pattern, re.I)
    for pattern in (
        r"\bслужебн(?:ое|ый|ого)\s+(?:сообщени|комментари)",
        r"\b(?:это\s+)?автоматическ(?:ое|ое\s+сообщение|ий\s+комментарий)",
        r"\bсообщени[ея]\s+(?:сформирован|сгенерирован|отправлен)\w*\s+автоматически",
        r"<!--\s*mirror-mr:",
        r"\b(?:automated|auto-generated|system|service)\s+(?:message|comment|note)\b",
        r"\bgenerated\s+by\s+(?:an?\s+)?(?:ai|agent|bot)\b",
        r"\b(?:ai|agent)[-\s]?generated\b",
        r"\bкак\s+(?:ии|ai|ии-агент|ai-агент)\b",
        r"\b(?:перенес[её]н[оа]?|перенос\s+комментари\w*)\s+из\s+github\b",
        r"\btransfer(?:red)?\s+from\s+github\b",
        r"\bслужебный\s+ответ\b",
        r"\b(?:проверено|reviewed)\s+(?:by\s+)?(?:agent|ai|bot|агентом|ии)\b",
        r"\bревью\s+(?:выполнено|проведено)\s+(?:агентом|ии|ai)\b",
    )
)
_EXCLUDE_TERMS = ("убери", "удали", "исключи", "не перенос", "не нужен", "не надо", "пропусти", "skip", "exclude", "remove", "drop", "delete")
_REWRITE_IMPERATIVE_RE = re.compile(
    r"^(?:(?:please|pls|kindly|пожалуйста)\s+)?(?:"
    r"rewrite|reword|rephrase|edit|fix|revise|shorten|add\s+(?:an?\s+|some\s+|more\s+)?examples?|"
    r"перепиш(?:и|ите)|исправь(?:те)?|переформулируй(?:те)?|отредактируй(?:те)?|поправь(?:те)?|"
    r"сократи(?:те)?|измени(?:те)?|добавь(?:те)?\s+пример(?:ы|ов)?)\b"
)
_QUESTION_START_RE = re.compile(
    r"^(?:is|are|was|were|am|do|does|did|can|could|would|should|will|shall|have|has|had|may|might|"
    r"what|when|where|why|how|who|which|что|кто|где|когда|почему|зачем|как|какой|какая|какое|какие|"
    r"разве|неужели|можно)\b"
)
_APPROVE_CLAUSE_RE = re.compile(
    r"^(?:(?:i|я)\s+)?(?:согласовано|согласен|согласна|принято|верно|переноси|перенеси|ок|ok|okay|approve|approved|agree|agreed|lgtm|yes|да)$",
    re.I,
)


def find_github_links(text: str) -> list[str]:
    return [match.group(0) for match in _GITHUB_LINK_RE.finditer(text or "")]


def is_agent_service_message(text: str, flagged: bool = False) -> bool:
    if flagged:
        return True
    return any(pattern.search(text or "") for pattern in _AGENT_PATTERNS)


def rewrite_missing_edited_body(comment: dict[str, Any]) -> bool:
    return comment.get("edited_body") is None or not str(comment.get("edited_body") or "").strip()


def validate_transfer_content(comment: dict[str, Any], body: str, *, action: str | None = None) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if action == "rewrite_and_transfer" and rewrite_missing_edited_body(comment):
        issues.append({"reason": "rewrite_missing_edited_body", "message": "Rewrite requested but edited_body is missing; refusing to publish original text"})
    if not (body or "").strip():
        issues.append({"reason": "empty_body", "message": "Comment body is empty"})
    links = find_github_links(body or "")
    if links:
        issues.append({"reason": "github_link", "message": "GitHub links are forbidden in transferred comments", "matches": links[:5]})
    if is_agent_service_message(body or "", bool(comment.get("service_message"))):
        issues.append({"reason": "agent_service_message", "message": "Agent service messages and boilerplate are forbidden"})
    return issues


_NEGATION_RE = re.compile(
    r"\b(?:не|нет|нельзя|против|no|not|never|cannot|can['’]?t|couldn['’]?t|won['’]?t|wouldn['’]?t|shouldn['’]?t|unable|don['’]?t|disagree|reject(?:ed)?|decline(?:d)?)\b"
)


def _clauses(text: str) -> list[str]:
    return [part for part in (chunk.strip(" .!") for chunk in re.split(r"[,;.!]+", text)) if part]


def _is_question(text: str) -> bool:
    return "?" in text or bool(re.search(r"\bли\b", text)) or any(_QUESTION_START_RE.match(part) for part in _clauses(text))


def _is_explicit_rewrite_instruction(text: str) -> bool:
    return any(_REWRITE_IMPERATIVE_RE.match(part) for part in _clauses(text))


def _is_explicit_affirmative(text: str) -> bool:
    if "?" in text:
        return False
    clauses = _clauses(text)
    return bool(clauses) and all(_APPROVE_CLAUSE_RE.fullmatch(part) for part in clauses)


def classify_response(response: str | None) -> str:
    text = " ".join((response or "").lower().replace("ё", "е").split())
    if not text or text in ("нет ответа", "нет", "—", "-", "n/a"):
        return "leave_pending"
    if _is_question(text):
        return "leave_pending"
    if any(term in text for term in _EXCLUDE_TERMS):
        return "exclude"
    if _NEGATION_RE.search(text):
        return "leave_pending"
    if _is_explicit_rewrite_instruction(text):
        return "rewrite_and_transfer"
    if _is_explicit_affirmative(text):
        return "transfer_verbatim"
    return "leave_pending"


def desired_body_for(comment: dict[str, Any], action: str) -> str:
    if action in ("transfer_verbatim", "rewrite_and_transfer", "already_published"):
        if comment.get("edited_body") is not None:
            return str(comment["edited_body"])
        return str(comment["body"])
    return str(comment["body"])


def _table_cell(value: Any) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def render_table(rows: list[dict[str, Any]]) -> str:
    lines = ["| Комментарий | Твой ответ | Действие |", "|---|---|---|"]
    for row in rows:
        lines.append(f"| {_table_cell(row['comment'])} | {_table_cell(row['response'])} | {_table_cell(row['action_label'])} |")
    return "\n".join(lines)


def format_summary_report(counts: dict[str, int]) -> str:
    width = max(len(label) for label in _SUMMARY_LABELS) + 2
    return "\n".join(f"{label:<{width}}{counts[label]}" for label in _SUMMARY_LABELS)


def _counts_ru(agreed: int, published: int, confirmed: int, pending: int, duplicates: int) -> dict[str, int]:
    return {
        "Согласовано": agreed,
        "Опубликовано": published,
        "Подтверждено": confirmed,
        "Ожидают повтора": pending,
        "Дубликатов": duplicates,
    }


def _counts_en(agreed: int, published: int, confirmed: int, pending: int, duplicates: int) -> dict[str, int]:
    return {
        "agreed": agreed,
        "published": published,
        "confirmed": confirmed,
        "pending_retry": pending,
        "duplicates": duplicates,
    }
