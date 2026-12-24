"""Bilingual natural-language command search over the live CLI specification.

The index is built in an in-memory sqlite3 FTS5 table on every call so result
metadata (command names, descriptions, options, constraints and kinds) always
reflects the current ``COMMAND_SPECS``. No external dependencies or persistent
files are used.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any

from . import SCHEMA_VERSION
from .models import EXIT_INVALID, TGitlabError, build_next_actions

MAX_SEARCH_LIMIT = 50
MAX_QUERY_CHARS = 512
MAX_TOKENS = 12
MAX_TOKEN_CHARS = 48

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")

_EN_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for",
        "from", "how", "i", "in", "is", "it", "me", "my", "of", "on", "or",
        "please", "that", "the", "this", "to", "with", "after", "before",
    }
)
_RU_STOPWORDS = frozenset(
    {
        "а", "без", "бы", "в", "во", "вот", "вы", "да", "для", "до", "его",
        "ее", "если", "есть", "же", "за", "и", "из", "или", "как", "ко",
        "к", "ли", "мне", "мой", "мою", "мы", "на", "надо", "не", "но",
        "о", "об", "он", "она", "они", "от", "по", "под", "после", "перед",
        "пожалуйста", "при", "про", "с", "со", "у", "что", "это", "я",
    }
)
_STOPWORDS = _EN_STOPWORDS | _RU_STOPWORDS

# Longest suffixes first. The search only needs light normalisation so that
# common Russian inflections of intent words and synonyms meet at one stem.
_RU_SUFFIXES = (
    "иями", "ием", "ией", "иях", "иям", "ями", "ами", "ов", "ев", "ей",
    "ой", "ий", "ый", "ая", "яя", "ое", "ее", "ие", "ые", "ую", "юю",
    "ия", "ья", "ию", "ью", "ии", "ах", "ях", "ам", "ям", "ем", "им",
    "ом", "ать", "ять", "ить", "еть", "уть", "ыть", "ешь", "ишь", "ете",
    "ите", "ут", "ют", "ат", "ят", "ы", "и", "а", "я", "о", "е", "у",
    "ю", "ь", "й",
)

# Bilingual intent synonyms for every command in COMMAND_SPECS. Metadata such
# as descriptions, options and constraints is derived dynamically from the
# live spec at query time; this map only adds human intent vocabulary.
INTENT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "remediation-overview": (
        "remediation overview", "remediation plan", "read remediation",
        "blockers", "decision templates", "what blocks merge",
        "план исправлений", "обзор исправлений", "блокеры",
        "шаблоны решений", "причины блокировки", "что мешает мержу",
    ),
    "remediate-mr": (
        "remediate mr", "remediation", "fix blockers", "resolve blockers",
        "retry safe jobs", "исправить mr", "устранить блокеры",
        "исправление замечаний", "перезапустить безопасные джобы",
        "решение проблем mr",
    ),
    "apply-commit": (
        "apply commit", "commit to mr", "push local commit",
        "cherry pick commit", "применить коммит", "залить коммит в mr",
        "добавить коммит в mr", "перенести локальный коммит",
    ),
    "transfer-review": (
        "transfer review", "transfer-review", "transfer pr comments",
        "github pr comments to gitlab", "mirror pr review comments",
        "перенести комментарии pr", "перенос ревью комментариев",
        "перенести замечания github в gitlab",
    ),
    "source-identity": (
        "source identity", "verify source branch", "branch head sha",
        "paired ref evidence", "source project", "источник ветки",
        "проверить источник mr", "голова ветки sha",
        "идентичность источника", "парное состояние ветки",
    ),
    "overview": (
        "overview", "mr overview", "status overview", "failed job ids",
        "approvals pipeline status", "обзор mr", "краткая сводка mr",
        "статус mr", "апрувы пайплайн",
    ),
    "diff": (
        "diff", "mr diff", "changes", "patch", "show diff", "дифф", "диф",
        "изменения mr", "патч", "показать изменения",
    ),
    "discussions": (
        "discussions", "search discussions", "review comments", "threads",
        "notes", "unresolved comments", "comments", "обсуждения",
        "поиск обсуждений", "комментарии ревью", "треды", "тред",
        "неразрешенные обсуждения", "замечания", "найти обсуждения",
    ),
    "reply": (
        "reply", "reply to discussion", "answer comment", "respond thread",
        "ответить", "ответ в обсуждении", "ответить на комментарий",
        "ответить в треде", "реплай",
    ),
    "resolve": (
        "resolve", "resolve discussion", "unresolve", "close thread",
        "reopen thread", "решить обсуждение", "закрыть обсуждение",
        "разрешить тред", "открыть обсуждение заново", "закрыть тред",
        "резолв",
    ),
    "comment-line": (
        "comment line", "inline comment", "review comment on line",
        "publish inline position", "комментарий к строке",
        "инлайн комментарий", "замечание к строке", "прокомментировать строку",
    ),
    "create-mr": (
        "create mr", "new merge request", "open mr", "create draft mr",
        "создать mr", "создать merge request", "открыть mr", "новый mr",
        "создать запрос на слияние",
    ),
    "set-draft": (
        "set draft", "mark ready", "toggle draft", "convert to draft",
        "ready for review", "перевести в драфт", "сделать черновиком",
        "пометить готовым", "снять драфт", "готов к ревью",
    ),
    "close-mr": (
        "close mr", "close merge request", "cancel mr", "закрыть mr",
        "закрыть merge request", "отменить mr",
    ),
    "append-image": (
        "append image", "attach image", "upload screenshot",
        "add picture to description", "добавить изображение",
        "прикрепить картинку", "загрузить скриншот",
        "добавить скриншот в описание",
    ),
    "rebase": (
        "rebase", "rebase mr", "update branch from target", "sync target branch",
        "ребейз", "ребейс", "перебазировать mr", "обновить ветку из target",
        "перебазирование",
    ),
    "approve": (
        "approve", "approve mr", "approval", "lgtm", "give approval",
        "одобрить", "апрув", "апрувить", "одобрение mr", "поставить апрув",
        "лайк", "одобрить mr",
    ),
    "job-artifacts": (
        "job artifacts", "download artifacts", "playwright snapshots",
        "export screenshots manifest", "артефакты джобы", "артефакты job",
        "скачать артефакты", "скриншоты playwright", "экспорт манифеста",
    ),
    "job-log": (
        "job log", "job trace", "ci log", "read job output",
        "failed job log", "лог джобы", "лог job", "трейс джобы",
        "вывод джобы", "лог упавшей джобы", "логи ci", "логи джобы",
    ),
    "job-retry": (
        "job retry", "retry job", "retry failed ci", "rerun job",
        "перезапустить джобу", "повторить джобу", "ретрай джобы",
        "перезапуск упавшей джобы", "повторить job", "перезапустить job",
    ),
    "pipeline-verify": (
        "pipeline verify", "verify pipeline", "strict pipeline verdict",
        "required checks", "profile gate", "проверить пайплайн",
        "верификация пайплайна", "строгий вердикт пайплайна",
        "обязательные проверки", "профиль проверок",
    ),
    "mr-summary": (
        "mr summary", "summarize mrs", "multiple mr summary",
        "batch mr list", "сводка по mr", "сводка списка mr",
        "суммаризировать mr", "несколько mr",
    ),
    "ci-wait": (
        "ci wait", "wait pipeline", "wait for ci", "poll pipeline status",
        "ждать ci", "дождаться пайплайна", "ожидание ci",
        "опрашивать пайплайн",
    ),
    "merge-mr": (
        "merge mr", "merge", "merge after approval", "merge pull request",
        "squash merge", "remove source branch", "влить mr",
        "влить после апрува", "влить после одобрения", "слить mr", "мерж",
        "смержить", "слияние mr", "объединить ветки", "мержить",
    ),
    "auto-merge": (
        "auto merge", "auto-merge", "automatic merge", "background merge worker",
        "enable auto merge", "disable auto merge", "auto merge status",
        "auto merge list", "auto merge history", "auto merge exclude",
        "auto merge include", "auto merge sync", "auto merge unpause",
        "exclude mr auto merge", "include mr auto merge", "unpause auto merge",
        "resume paused auto merge",
        "авто мерж", "автомерж",
        "автоматическое слияние", "автослияние", "включить авто мерж",
        "выключить авто мерж", "статус авто мержа", "история авто мержа",
        "список авто мержа", "исключить mr из авто мержа",
        "вернуть mr в авто мерж", "снять паузу авто мержа",
        "возобновить авто мерж", "синхронизировать авто мерж",
    ),
    "read-chunk": (
        "read chunk", "read chunk handle", "next chunk", "paginated chunk",
        "прочитать чанк", "читать чанк", "следующий чанк", "кусок ответа",
        "читать часть вывода",
    ),
    "validate": (
        "validate", "validate command", "dry run check",
        "check arguments offline", "validate params", "валидировать",
        "проверить аргументы", "офлайн проверка команды",
        "проверка параметров", "проверить команду",
    ),
    "status": (
        "status", "operation status", "inspect op id", "check operation state",
        "статус операции", "статус op id", "проверить состояние операции",
        "состояние операции",
    ),
    "resume": (
        "resume", "resume operation", "reconcile op id",
        "recover interrupted operation", "продолжить операцию",
        "восстановить операцию", "резюмировать операцию", "сверить op id",
        "восстановить прерванную операцию",
    ),
    "search": (
        "search", "find a command", "search commands by intent",
        "найти команду", "поиск команд", "подобрать команду по описанию",
    ),
    "workflows": (
        "workflows", "workflow examples", "end to end examples", "how to guide",
        "сценарии работы", "примеры workflows", "воркфлоу",
        "примеры использования", "как работать",
    ),
    "eval": (
        "eval", "run evals", "agent eval scenarios", "offline evaluation",
        "metrics baseline", "оценка", "запустить eval",
        "сценарии оценки агента", "офлайн оценка", "метрики baseline",
    ),
    "routing": (
        "routing", "routing guard", "temporary routing exception",
        "disable routing guard", "enable routing guard", "routing status",
        "роутинг", "защита роутинга", "временное исключение роутинга",
        "отключить защиту роутинга", "включить защиту роутинга",
        "статус роутинга",
    ),
}


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")


def _stem(token: str) -> str:
    if _CYRILLIC_RE.search(token):
        for suffix in _RU_SUFFIXES:
            if token.endswith(suffix) and len(token) - len(suffix) >= 3:
                return token[: -len(suffix)]
        return token
    if not token.isascii() or not token.isalpha():
        return token
    stem = token
    if len(stem) > 4 and stem.endswith("ies"):
        stem = stem[:-3] + "y"
    elif len(stem) > 4 and stem.endswith(("sses", "shes", "ches", "xes", "zes")):
        stem = stem[:-2]
    elif len(stem) > 3 and stem.endswith("s") and not stem.endswith("ss"):
        stem = stem[:-1]
    elif len(stem) > 5 and stem.endswith("ing"):
        stem = stem[:-3]
    elif len(stem) > 4 and stem.endswith("ed"):
        stem = stem[:-2]
    if len(stem) > 3 and stem.endswith("e"):
        stem = stem[:-1]
    return stem


def _tokenize(text: str, *, drop_stopwords: bool = True) -> list[str]:
    out: list[str] = []
    for raw in _WORD_RE.findall(_fold(str(text))):
        token = raw[:MAX_TOKEN_CHARS]
        if not token:
            continue
        if drop_stopwords and token in _STOPWORDS:
            continue
        stemmed = _stem(token)
        if stemmed:
            out.append(stemmed)
    return out


def _index_text(text: str) -> str:
    return " ".join(_tokenize(text))


def _validated_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TGitlabError(
            "invalid_search_limit",
            "Search limit must be an integer",
            exit_code=EXIT_INVALID,
            hint=f"Pass a limit between 1 and {MAX_SEARCH_LIMIT}",
        )
    if not 1 <= limit <= MAX_SEARCH_LIMIT:
        raise TGitlabError(
            "invalid_search_limit",
            f"Search limit must be between 1 and {MAX_SEARCH_LIMIT}",
            exit_code=EXIT_INVALID,
            hint=f"Pass a limit between 1 and {MAX_SEARCH_LIMIT}",
        )
    return limit


def _validated_tokens(query: Any) -> list[str]:
    if not isinstance(query, str):
        raise TGitlabError(
            "invalid_search_query",
            "Search query must be a string",
            exit_code=EXIT_INVALID,
            hint='Pass a short natural-language query, e.g. "search discussions"',
        )
    if not query.strip():
        raise TGitlabError(
            "invalid_search_query",
            "Search query is empty",
            exit_code=EXIT_INVALID,
            hint='Pass a command name or intent, e.g. "поиск обсуждений" or "merge mr"',
        )
    bounded = query[:MAX_QUERY_CHARS]
    cleaned = "".join(
        " " if unicodedata.category(ch).startswith("C") else ch for ch in bounded
    )
    raw_tokens = _WORD_RE.findall(_fold(cleaned))
    tokens: list[str] = []
    for raw in raw_tokens:
        token = raw[:MAX_TOKEN_CHARS]
        if token in _STOPWORDS:
            continue
        stemmed = _stem(token)
        if stemmed and stemmed not in tokens:
            tokens.append(stemmed)
        if len(tokens) >= MAX_TOKENS:
            break
    return tokens


def _command_specs() -> list[dict[str, Any]]:
    from .spec import COMMAND_SPECS

    return [spec for spec in COMMAND_SPECS if isinstance(spec, dict) and str(spec.get("name") or "").strip()]


def _build_index(specs: list[dict[str, Any]]) -> tuple[sqlite3.Connection, list[dict[str, str]]]:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE VIRTUAL TABLE intent_fts USING fts5("
        "name, summary, synonyms, options, constraints, kind, "
        "tokenize='unicode61 remove_diacritics 2')"
    )
    records: list[dict[str, str]] = []
    rows: list[tuple[int, str, str, str, str, str, str]] = []
    for rowid, spec in enumerate(specs, start=1):
        name = str(spec.get("name") or "").strip()
        summary = str(spec.get("summary") or "").strip()
        options = spec.get("options") or []
        option_text = " ".join(
            f"{opt.get('name', '')} {opt.get('help', '')}"
            for opt in options
            if isinstance(opt, dict)
        )
        constraints = " ".join(str(item) for item in (spec.get("constraints") or []))
        kind = str(spec.get("kind") or "").strip()
        synonyms = " ".join(INTENT_SYNONYMS.get(name, ()))
        rows.append(
            (
                rowid,
                _index_text(name),
                _index_text(summary),
                _index_text(synonyms),
                _index_text(option_text),
                _index_text(constraints),
                _index_text(kind),
            )
        )
        records.append({"name": name, "description": summary})
    conn.executemany(
        "INSERT INTO intent_fts(rowid, name, summary, synonyms, options, constraints, kind) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return conn, records


def _contiguous(needle: tuple[str, ...], haystack: tuple[str, ...]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    return any(
        haystack[index:index + len(needle)] == needle
        for index in range(len(haystack) - len(needle) + 1)
    )


def _no_match_result() -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "command": "search",
        "results": [],
        "next_actions": build_next_actions(
            [
                {
                    "kind": "list_commands",
                    "command": "t-gitlab --help --json",
                    "reason": "No command matched the query; list every command and retry with a command name or action word",
                    "args": {},
                },
                {
                    "kind": "workflows",
                    "command": "t-gitlab workflows",
                    "reason": "Browse end-to-end workflow examples to find the right command",
                    "args": {},
                },
            ]
        ),
    }


def search_commands(query: str, limit: int = 5) -> dict[str, Any]:
    """Search COMMAND_SPECS for commands matching a bilingual RU/EN intent.

    Returns a ``t-gitlab/1`` result payload. Invalid queries or limits raise
    ``TGitlabError`` with ``EXIT_INVALID``; unmatched queries return ``ok`` with
    empty results and explicit next-action guidance.
    """
    validated_limit = _validated_limit(limit)
    tokens = _validated_tokens(query)
    if not tokens:
        return _no_match_result()

    specs = _command_specs()
    if not specs:
        return _no_match_result()
    conn, records = _build_index(specs)
    try:
        fts_query = " OR ".join(f'"{token}"' for token in tokens)
        rows = conn.execute(
            "SELECT rowid, bm25(intent_fts, 8.0, 2.0, 5.0, 1.0, 1.0, 0.2) AS rank "
            "FROM intent_fts WHERE intent_fts MATCH ? ORDER BY rank ASC, rowid ASC",
            (fts_query,),
        ).fetchall()
    finally:
        conn.close()

    query_tuple = tuple(tokens)
    normalized_synonyms: dict[str, list[tuple[str, ...]]] = {}
    scored: list[tuple[float, int, dict[str, str]]] = []
    for rowid, rank in rows:
        record = records[rowid - 1]
        name = record["name"]
        score = float(rank)
        name_tokens = tuple(_tokenize(name))
        if query_tuple == name_tokens:
            score -= 600.0
        elif name_tokens and all(token in name_tokens for token in query_tuple):
            score -= 120.0
        if len(query_tuple) >= 2:
            if name not in normalized_synonyms:
                normalized_synonyms[name] = [
                    tuple(_tokenize(phrase))
                    for phrase in INTENT_SYNONYMS.get(name, ())
                ]
            phrases = [phrase for phrase in normalized_synonyms[name] if phrase]
            if any(_contiguous(query_tuple, phrase) for phrase in phrases):
                score -= 1000.0
            elif any(all(token in phrase for token in query_tuple) for phrase in phrases):
                score -= 250.0
        scored.append((score, rowid, record))

    scored.sort(key=lambda item: (item[0], item[1]))
    results = [
        {
            "command": record["name"],
            "description": record["description"],
            "help": f"t-gitlab {record['name']} --help --json",
        }
        for _, _, record in scored[:validated_limit]
    ]
    if not results:
        return _no_match_result()

    top = results[0]["command"]
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "command": "search",
        "results": results,
        "next_actions": build_next_actions(
            [
                {
                    "kind": "help",
                    "command": f"t-gitlab {top} --help --json",
                    "reason": f"Inspect exact options, constraints, and machine schema for '{top}'",
                    "args": {"command": top},
                }
            ]
        ),
    }
