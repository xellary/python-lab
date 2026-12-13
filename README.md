# school-lab — Система приёма и анализа учебных работ

Основа системы онлайн-школы для приёма, строгой валидации, неизменяемого хранения и анализа учебных сдач.

- **Траектория:** Python Core
- **Уровень:** Основной (ЛР 1 — ЛР 4, релиз `1.0.0`)
- **Требования к среде:** Python 3.12+, только стандартная библиотека (нулевые runtime-зависимости)

## Структура проекта (`src-layout`)

```text
.
├── pyproject.toml
├── config.example.json
├── README.md
├── AI_USAGE.md
├── REPORT.md
├── REPORT_LAB2.md
├── REPORT_LAB3.md
├── REPORT_LAB4.md
├── data/
│   ├── assignments.json          # Спецификации заданий и разрешённые шаблоны
│   ├── submissions.jsonl         # 12 корректных синтетических сдач (ЛР 1)
│   ├── invalid_submissions.jsonl # 12 записей с разными ошибками JSON/схемы
│   ├── mixed_submissions.jsonl   # Смешанный файл: валидные, битый JSON, дубликат и конфликт
│   ├── corpus_submissions.jsonl  # Расширенный корпус из 36 сдач (ЛР 2)
│   ├── corpus_metadata.json      # Происхождение вариантов, family_id и разбиение tuning/evaluation
│   └── labeled_pairs.json        # 48 размеченных пар (derivation_relation, template_only)
├── src/
│   └── school_lab/
│       ├── __init__.py           # Публичный API пакета
│       ├── __main__.py           # Запуск через `python -m school_lab`
│       ├── errors.py             # SubmissionError (code/field/message), AnalysisFailure
│       ├── models.py             # Frozen slotted dataclass-модели и AnalysisContext
│       ├── parsing.py            # Строгий decode_json, parse_submission, load_assignments
│       ├── hashing.py            # Канонический JSON + SHA-256 (submission_hash, config_hash)
│       ├── repositories.py       # Protocol SubmissionRepository + InMemorySubmissionRepository
│       ├── sources.py            # Protocol SubmissionSource + InMemorySource + JSONLSource
│       ├── analyzers.py          # Protocol Analyzer, validate_report, LengthAnalyzer, TemplateAnalyzer, AnalyzerRegistry
│       ├── extensions.py         # Дополнительный анализатор AIDeclarationAnalyzer
│       ├── features.py           # Потоковый конвейер read->validate->features, tokenize 3-граммы и нормализованный AST
│       ├── similarity.py         # Jaccard, SimilarityIndex (top-k, без self-match), SimilarityAnalyzer
│       ├── evaluation.py         # Подбор порога на tuning, метрики на evaluation, проверка утечки семейств
│       ├── executor.py           # BoundedJobExecutor (concurrency_limit, queue_limit, тайм-аут, отмена) и ControllableAnalyzer
│       ├── storage.py            # Protocol LabStorage, InMemoryLabStorage и SQLiteLabStorage (транзакции, idempotency_key, backup/restore)
│       ├── reliability.py        # RetryPolicy, StructuredEventLogger, ReliablePipelineRunner, диагностика, TeacherDecision/feedback
│       ├── services.py           # SubmissionService, import_source, AnalysisService
│       └── cli.py                # CLI-команды `import`, `submit`, `analyze`, `status`, `report`, `evaluate`, `run-pipeline`, `diagnostics`, `decide`, `decisions`, `feedback`, `backup`, `restore`
└── tests/
    ├── helpers.py                # Фабрики тестовых данных
    ├── test_parsing.py           # Тесты парсинга, валидации, неизменности, хешей
    ├── test_acceptance.py        # Тесты приёма, дубликатов, конфликтов и CLI import
    ├── test_sources.py           # Контрактные тесты источников и освобождения файла
    ├── test_analyzers.py         # Контрактные тесты анализаторов, границ evidence, реестра и расширения
    ├── test_similarity.py        # Тесты корпуса, потокового извлечения признаков, AST и сравнения
    ├── test_evaluation.py        # Тесты оценки качества, утечки семейств и эквивалентности оптимизации
    ├── test_executor.py          # Детерминированные тесты лимитов, очереди, отмены и тайм-аутов
    ├── test_storage.py           # Контрактные тесты in-memory/SQLite, rollback, идемпотентности и CLI между процессами
    ├── test_reliability.py       # Тесты permanent/transient повторов, crash в двух точках, восстановления и логов
    └── test_release.py           # Тесты TeacherDecision, сквозного CLI-сценария, backup/restore и нового plugin
```

## Установка в чистое окружение

### Локальная установка без доступа к сети (через wheel)

```powershell
python -m pip wheel --no-build-isolation --no-deps . -w dist
python -m venv .venv
.\.venv\Scripts\python -m pip install --no-deps dist\school_lab-1.0.0-py3-none-any.whl
```

### Обычная установка (при наличии доступа к PyPI)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install .
```

## Использование CLI

### 1. Импорт JSONL-файла (`import`)

```powershell
school-lab import data/submissions.jsonl
school-lab import data/mixed_submissions.jsonl
school-lab import data/invalid_submissions.jsonl
```

Также поддерживается запуск через модуль:

```powershell
python -m school_lab import data/submissions.jsonl
```

Политика кодов возврата CLI:
- `0` — все строки успешно импортированы (допускаются `accepted` и `duplicate`), `errors` пуст;
- `1` — в файле встретились ошибки отдельных строк (`invalid_json`, `schema_error`, `unsupported_version`, `conflict`), но обработка продолжилась до конца; JSON-отчёт в `stdout`, `stderr` пуст;
- `2` — источник недоступен (ошибка ОС / кодировки); JSON-ошибка выводится в `stderr`, `stdout` пуст.

### 2. Импорт и запуск анализаторов (`analyze`)

```powershell
school-lab analyze data/submissions.jsonl --assignments data/assignments.json --analyzer all
school-lab analyze data/submissions.jsonl --assignments data/assignments.json --analyzer length
school-lab analyze data/submissions.jsonl --assignments data/assignments.json --analyzer template
```

### 3. Оценка методов сходства на размеченном корпусе (`evaluate`)

```powershell
school-lab evaluate data/corpus_submissions.jsonl --assignments data/assignments.json --metadata data/corpus_metadata.json --pairs data/labeled_pairs.json
```

### 4. Пакетное выполнение и сохранение состояния в SQLite (`submit`, `analyze --db`, `status`, `report`)

```powershell
school-lab submit data/submissions.jsonl --db state.db
school-lab analyze --db state.db --assignments data/assignments.json --submission-id sub-001 --analyzer length --idempotency-key key-1
school-lab status --db state.db --submission-id sub-001
school-lab report --db state.db --submission-id sub-001
```

### 5. Устойчивый конвейер, ручной разбор и резервное копирование SQLite

```powershell
school-lab run-pipeline data/submissions.jsonl --db state.db --assignments data/assignments.json --analyzer all
school-lab diagnostics --db state.db
school-lab decide --db state.db --report-id <report_id> --teacher-id teacher-01 --outcome no_issue --rationale "Замечаний нет"
school-lab decisions --db state.db --report-id <report_id>
school-lab feedback --db state.db --submission-id sub-003
school-lab backup --db state.db --out backup.db
school-lab restore --backup backup.db --db restored.db
```

## Plugin API

Любой пользовательский анализатор реализует структурный контракт `Analyzer` (`Protocol`):
- свойства/атрибуты `analyzer_id: str` и `analyzer_version: str`;
- метод `analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport`, возвращающий отчёт через `make_report(...)` с корректными 1-based диапазонами `Evidence`.

Подключение выполняется через `AnalyzerRegistry.register(name, factory)` без изменения `AnalysisService` и `ReliablePipelineRunner`. Анализатор не принимает решений преподавателя (`TeacherDecision`) и не исполняет сдаваемый код.

## Схема данных SQLite

`SQLiteLabStorage` использует таблицы `submissions`, `jobs` (`UNIQUE(idempotency_key)`), `job_attempts`, `reports` (`UNIQUE(job_id)`) и `teacher_decisions` с включёнными `PRAGMA foreign_keys = ON` и `WAL`. Пример параметров запуска приведён в `config.example.json`.

## Политика анализаторов

- **`LengthAnalyzer` (`length`, v1.0):** подсчитывает непустые строки (`line.strip()`) отдельно для `text` и `code`, формирует `Finding(kind="rubric_feedback", score=None, ...)` со ссылками `Evidence` на исходные 1-based номера строк. Длина работы не оценивает её корректность.
- **`TemplateAnalyzer` (`template`, v1.0):** ищет точные совпадения полных строк разрешённого шаблона `Assignment.allowed_template` в `submission.code` без нормализации пробелов. Завершающий перевод строки не создаёт фиктивную пустую строку (политика `str.splitlines()`). Пустой или состоящий только из пробелов шаблон не даёт совпадений. Возвращает `Finding(kind="similarity", score=None, ...)` с явным пояснением, что совпадение с разрешённым шаблоном допустимо и не является основанием для санкций.
- **Подключение дополнительного анализатора без изменения `AnalysisService`:**

```python
from school_lab import AnalysisContext, AnalysisService, InMemorySubmissionRepository, build_default_registry
from school_lab.extensions import AIDeclarationAnalyzer

registry = build_default_registry()
registry.register("ai_declaration", AIDeclarationAnalyzer)
service = AnalysisService(repository, registry)
report = service.run("sub-003", "ai_declaration", context)
```

## Запуск тестов

После установки пакета в окружение:

```powershell
python -m unittest discover -s tests -v
```

Если установлен `pytest`, весь набор тестов также совместим с ним:

```powershell
python -m pytest -v
```
