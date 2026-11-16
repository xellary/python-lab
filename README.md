# school-lab — ЛР 1: Приём работ и расширяемые анализаторы

Основа системы онлайн-школы для приёма, строгой валидации, неизменяемого хранения и анализа учебных сдач.

- **Траектория:** Python Core
- **Уровень:** Основной (Этап А + Этап Б)
- **Требования к среде:** Python 3.12+, только стандартная библиотека (нулевые runtime-зависимости)

## Структура проекта (`src-layout`)

```text
.
├── pyproject.toml
├── README.md
├── AI_USAGE.md
├── REPORT.md
├── data/
│   ├── assignments.json          # Спецификации заданий и разрешённые шаблоны
│   ├── submissions.jsonl         # 12 корректных синтетических сдач
│   ├── invalid_submissions.jsonl # 12 записей с разными ошибками JSON/схемы
│   └── mixed_submissions.jsonl   # Смешанный файл: валидные, битый JSON, дубликат и конфликт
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
│       ├── services.py           # SubmissionService, import_source, AnalysisService
│       └── cli.py                # CLI-команды `import` и `analyze`
└── tests/
    ├── helpers.py                # Фабрики тестовых данных
    ├── test_parsing.py           # Тесты парсинга, валидации, неизменности, хешей
    ├── test_acceptance.py        # Тесты приёма, дубликатов, конфликтов и CLI import
    ├── test_sources.py           # Контрактные тесты источников и освобождения файла
    └── test_analyzers.py         # Контрактные тесты анализаторов, границ evidence, реестра и расширения
```

## Установка в чистое окружение

### Локальная установка без доступа к сети (через wheel)

```powershell
python -m pip wheel --no-build-isolation --no-deps . -w dist
python -m venv .venv
.\.venv\Scripts\python -m pip install --no-deps dist\school_lab-0.1.0-py3-none-any.whl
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
