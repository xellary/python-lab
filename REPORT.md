# Отчёт по лабораторной работе № 1

Работа выполнена по траектории Python Core (основной уровень, этапы А и Б) в среде Python 3.12.3 (Windows PowerShell 5.1) без сторонних runtime-зависимостей. Промежуточный результат отмечен тегом `lab-1-stage-a`, итоговый — `lab-1`.

## Выполненные требования

На этапе А собран устанавливаемый пакет в `src-layout` (`pyproject.toml`, `src/school_lab/`). Доменные модели (`Submission`, `AIDeclaration`, `Assignment`) описаны через `@dataclass(frozen=True, slots=True)`. В `parsing.py` реализованы строгий разбор JSON (`decode_json` отклоняет повтор ключей, `NaN` и `Infinity`) и валидация схемы (`parse_submission` проверяет обязательные поля, часовой пояс ISO 8601, запрет `bool` в `schema_version`, неизвестные поля и `ai_declaration`, не изменяя входной словарь). Ошибки возвращаются через `SubmissionError(code, field, message)` с различением `invalid_json`, `schema_error`, `unsupported_version` и `conflict`. Повторный `submission_id` с тем же SHA-256 возвращает `duplicate`, а с другим содержимым — `conflict` без перезаписи исходной записи в `InMemorySubmissionRepository`. CLI-команда `school-lab import` обрабатывает JSONL построчно, продолжает работу при ошибке в строке и выводит JSON с `accepted`, `duplicate` и `errors` (включая `line_no`).

На этапе Б добавлены `Analyzer` (`Protocol`), `AnalysisContext`, `AnalysisReport` (с `analyzer_id`, `analyzer_version` и `config_hash`), пограничная проверка `validate_report` и два анализатора: `LengthAnalyzer` (`rubric_feedback`, `score=None`, ссылки на исходные строки) и `TemplateAnalyzer` (`similarity`, `score=None`, пояснение о допустимости разрешённого шаблона). Реализованы два источника через `SubmissionSource` (`InMemorySource` и `JSONLSource` с контекстным менеджером), явный реестр фабрик `AnalyzerRegistry` и `AnalysisService` без ветвления по классам. Общие контрактные тесты (`SourceContractMixin`, `AnalyzerContractMixin`) проверяют оба источника и все анализаторы, включая подключение третьего анализатора `AIDeclarationAnalyzer` (`extensions.py`) без изменения `AnalysisService`.

## Архитектурные решения

Вместо наследования от `ABC` использован `typing.Protocol`. `ABC` задаёт номинальную иерархию и обязывает реализации наследоваться от базового класса, а `Protocol` описывает структурный контракт — достаточно реализовать нужные методы и свойства. Поскольку `Protocol` проверяется статически и не гарантирует поведения во время выполнения, инварианты дополнительно проверяются контрактными тестами и функцией `validate_report`.

Аннотации типов в Python не выполняют runtime-проверку (например, `bool` наследуется от `int`, а `bool("false")` даёт `True`), поэтому внешние данные валидируются явно в `parsing.py`, а отчёты анализаторов — на выходе `AnalysisService.run`. Пользователь CLI получает структурированный JSON в `stdout` (код `0` при полном успехе, `1` при ошибках отдельных строк) и JSON-ошибку в `stderr` при недоступности файла (код `2`); исходный код студентов в логи не записывается.

Файловым ресурсом владеет контекстный менеджер `JSONLSource.open()`, который гарантированно закрывает дескриптор в `__exit__` при полном чтении, раннем `break` и исключении потребителя (само исключение не подавляется). Неизменяемость моделей обеспечивается `frozen=True, slots=True` и кортежами вместо списков; для устойчивого отпечатка вместо рандомизируемого `hash()` используется `SHA-256` от канонического UTF-8 JSON (`sort_keys=True`, `separators=(",", ":")`).

## Проверка и примеры запуска

```powershell
python -m pip wheel --no-build-isolation --no-deps . -w dist
python -m venv .venv_clean
.\.venv_clean\Scripts\python -m pip install --no-deps --force-reinstall dist\school_lab-0.1.0-py3-none-any.whl
.\.venv_clean\Scripts\python -m unittest discover -s tests -v
```

В чистом окружении `.venv_clean` пройдены все 44 теста (`0.054 с`).

Успешный импорт (`school-lab import data/submissions.jsonl`, код возврата `0`):
```json
{"accepted": ["sub-001", "sub-002", "sub-003", "sub-004", "sub-005", "sub-006", "sub-007", "sub-008", "sub-009", "sub-010", "sub-011", "sub-012"], "duplicate": [], "errors": []}
```

Смешанный и конфликтный импорт (`school-lab import data/mixed_submissions.jsonl`, код возврата `1`):
```json
{"accepted": ["sub-001", "sub-002"], "duplicate": ["sub-001"], "errors": [{"line_no": 2, "code": "invalid_json", "field": "json", "message": "Ошибка разбора JSON около столбца 2"}, {"line_no": 4, "code": "conflict", "field": "submission_id", "message": "Сдача с тем же submission_id уже существует с другим содержимым; для новой версии требуется новый submission_id"}]}
```

Запуск `school-lab analyze data/submissions.jsonl --assignments data/assignments.json --analyzer all` (код `0`) принимает 12 сдач и формирует 24 провалидированных отчёта (`length` и `template`).

## Измерения (N = 5 000 синтетических сдач, Python 3.12.3)

| Сценарий | Результат | Комментарий |
|---|---|---|
| Импорт через `JSONLSource` / `InMemorySource` | `0.2479 с` / `0.2537 с` | `~20 166` / `~19 706 сдач/с` |
| `LengthAnalyzer` / `TemplateAnalyzer` (с `validate_report`) | `0.5993 с` / `0.5483 с` | `~8 344` / `~9 119 отчётов/с` |
| Пиковая память чтения `JSONLSource`: поток vs `list(records)` | `56.1 KiB` vs `9 216.7 KiB` | Потоковое чтение снижает пик в 164× |
| Пиковая память 5 000 моделей: `slots=True` vs без `slots` | `870.6 KiB` vs `1 217.4 KiB` | Экономия памяти 28.5% |

## Известные ограничения

Состояние `InMemorySubmissionRepository` существует только в рамках одного процесса и теряется после завершения CLI. Последовательность `get` → `add` не атомарна при многопоточном доступе (конкурентная обработка относится к ЛР 3), а импорт атомарен на уровне одной строки. `TemplateAnalyzer` выполняет только точное построчное сравнение без нечёткого сходства, `validate_report` не изолирует сторонний плагин на уровне ОС, а в `JSONLSource` не задан лимит длины одной строки.
