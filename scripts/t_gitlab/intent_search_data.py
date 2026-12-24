"""Bilingual intent synonym vocabulary for t-gitlab command search."""

from __future__ import annotations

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
    "update-mr": (
        "update mr", "edit mr", "change mr title", "change mr description",
        "update description", "обновить mr", "редактировать mr",
        "изменить заголовок mr", "изменить описание mr",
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
}


