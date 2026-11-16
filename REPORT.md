# Отчёт по лабораторной работе № 1: Приём работ и расширяемые анализаторы

## 1. Выбранная траектория и уровень

- **Траектория:** Python Core
- **Уровень:** Основной (Этап А + Этап Б).
- **Среда выполнения:** Python 3.12.3, Windows PowerShell 5.1, только стандартная библиотека Python (0 сторонних runtime-зависимостей).
- **Теги Git:**
  - `lab-1-stage-a` — промежуточный коммит после завершения Этапа А;
  - `lab-1` — итоговый коммит после завершения Этапа Б, тестов и отчёта.

---

## 2. Выполненные требования

### Этап А (Приём и валидация)

| Требование | Статус | Реализация |
|---|---|---|
| Пакет в `src-layout`, устанавливаемый в чистое окружение | Выполнено | `pyproject.toml`, `src/school_lab/` |
| Неизменяемые `dataclass`-модели (`Submission`, `AIDeclaration`, `Assignment`) | Выполнено | `@dataclass(frozen=True, slots=True)` в `src/school_lab/models.py` |
| Строгий разбор JSON (отказ на битом JSON, повторе ключей, `NaN`/`Infinity`) | Выполнено | `decode_json` в `src/school_lab/parsing.py` |
| Валидация обязательных полей, временной зоны, `schema_version` (`bool` запрещён), неизвестных полей и `ai_declaration` | Выполнено | `parse_submission` в `src/school_lab/parsing.py` |
| Структурированная ошибка (`code`, `field`, `message`), неизменность входа | Выполнено | `SubmissionError.to_dict()` в `src/school_lab/errors.py` |
| Различение `invalid_json`, `schema_error`, `unsupported_version` и `conflict` | Выполнено | `parsing.py`, `services.py` |
| Дедупликация (`duplicate`) по `submission_id` + SHA-256 и отказ при конфликте (`conflict`) без перезаписи | Выполнено | `SubmissionService.accept` + `InMemorySubmissionRepository` |
| CLI `import` с JSON-выводом (`accepted`, `duplicate`, `errors` с `line_no`), продолжение при ошибке строки | Выполнено | `school-lab import <path>` в `src/school_lab/cli.py` |
| Чистый доменный слой без `stdin`/HTTP и с аннотациями публичных функций | Выполнено | Все публичные функции и классы строго аннотированы |

### Этап Б (Контракты и расширения — Python Core)

| Требование | Статус | Реализация |
|---|---|---|
| Контракт `Analyzer` через `Protocol` + `AnalysisContext` + `AnalysisReport` (`analyzer_id`, `analyzer_version`, `config_hash`) | Выполнено | `src/school_lab/analyzers.py`, `src/school_lab/models.py` |
| `LengthAnalyzer`: непустые строки `text` и `code`, `rubric_feedback`, `score=None`, оригинальные 1-based строки в `evidence` | Выполнено | `LengthAnalyzer` в `src/school_lab/analyzers.py` |
| `TemplateAnalyzer`: точные строки разрешённого шаблона, `similarity`, `score=None`, пояснение о допустимости совпадения | Выполнено | `TemplateAnalyzer` в `src/school_lab/analyzers.py` |
| Два взаимозаменяемых источника: `JSONLSource` и `InMemorySource` через `SubmissionSource(Protocol)` | Выполнено | `src/school_lab/sources.py` |
| Контекстный менеджер для `JSONLSource`, закрытие файла при нормальном выходе, раннем `break` и исключении | Выполнено | `@contextmanager def open()` в `JSONLSource` |
| Явный реестр фабрик `AnalyzerRegistry`, композиция в `AnalysisService` без ветвления по классам | Выполнено | `AnalyzerRegistry`, `AnalysisService` |
| Пограничная проверка отчёта `validate_report` (включая диапазоны `evidence`, `score`, хеши) | Выполнено | `validate_report` в `src/school_lab/analyzers.py` |
| Общий набор контрактных тестов для обоих источников и всех анализаторов | Выполнено | `SourceContractMixin`, `AnalyzerContractMixin` |
| Подключение 3-го анализатора (проверка непустой AI-декларации при `used=true`) без правки `AnalysisService` | Выполнено | `AIDeclarationAnalyzer` в `src/school_lab/extensions.py` + тест в `tests/test_analyzers.py` |

---

## 3. Архитектурные решения и обоснование

### 3.1. Различие между `Protocol` и наследованием (`ABC`)

В проекте применена структурная типизация через `typing.Protocol` (`SubmissionRepository`, `SubmissionSource`, `Analyzer`, `SubmissionLookup`) и композиция вместо наследования:

- **Наследование (`ABC` + `@abstractmethod`)** задаёт *номинальную* иерархию: любая реализация обязана явно наследоваться от базового класса. Это удобно для разделения общего базового кода внутри одного пакета, но создаёт жёсткую связность — внешний плагин или тестовый двойник обязан импортировать и наследовать базовый класс.
- **`Protocol`** задаёт *структурный* контракт: любой класс, реализующий нужные методы и свойства с совместимыми сигнатурами, считается подходящей реализацией (например, `InMemorySource` и `JSONLSource` не наследуются от `SubmissionSource`, а `LengthAnalyzer`, `TemplateAnalyzer` и `AIDeclarationAnalyzer` — от `Analyzer`).
- **Важное ограничение:** `Protocol` проверяется статически (mypy/Pyright), но сам по себе не гарантирует поведенческих инвариантов во время выполнения (например, что файл закрывается после `break` или что `evidence` не выходит за границы текста). Поэтому `Protocol` дополнен **контрактными тестами** (`SourceContractMixin`, `AnalyzerContractMixin`) и **пограничной проверкой** `validate_report`.

### 3.2. Где выполняется валидация и почему аннотации типов не заменяют её

- Валидация внешних данных выполняется строго на границе домена в `src/school_lab/parsing.py`:
  1. `decode_json(line)` проверяет синтаксис JSON, запрещает дубликаты ключей (`object_pairs_hook`) и нестандартные константы `NaN`/`Infinity` (`parse_constant`).
  2. `parse_submission(raw)` проверяет точность набора ключей, типы полей (`type(schema_version) is int`, `type(used) is bool`), часовой пояс ISO 8601, непустоту `text`/`code` и согласованность `ai_declaration` без изменения исходного объекта `raw`.
  3. `validate_report(report, submission, context)` в `src/school_lab/analyzers.py` проверяет результат каждого анализатора на выходе `AnalysisService.run`.
- **Почему аннотации типов не заменяют валидацию:** в Python аннотации (`value: str`, `schema_version: int`, `-> AnalysisReport`) не приводят к автоматической проверке во время выполнения. Кроме того, в Python `bool` является подклассом `int` (`isinstance(True, int) == True`), а неявные приведения вроде `bool("false")` возвращают `True`. Поэтому входные данные из JSON всегда требуют явной runtime-валидации.

### 3.3. Какие исключения видит пользователь и как разделены слои ошибок

- **Доменный слой приёма (`SubmissionError`):** содержит структурированные поля `code`, `field`, `message` и метод `to_dict()`. Возможные коды: `invalid_json`, `schema_error`, `unsupported_version`, `conflict`.
- **Слой анализа (`AnalysisFailure`):** сигнализирует о неизвестном анализаторе, несовпадении задания, нарушении контракта `AnalysisReport` или внутреннем сбое плагина (исходная причина сохраняется через `raise ... from exc`, хранимая в репозитории сдача не изменяется).
- **Граница CLI (`src/school_lab/cli.py`):**
  - при ошибках отдельных строк JSONL пользователь видит структурированный JSON в `stdout` с полем `errors` (включая `line_no`, `code`, `field`, `message`) и код возврата `1` (без необработанного traceback);
  - при недоступности файла или ошибке кодировки пользователь видит JSON `{"code": "source_unavailable", "message": "..."}` в `stderr` и код возврата `2`;
  - исходный код студентов не попадает в логи (`logging.getLogger(__name__)` фиксирует только идентификаторы и статусы).

### 3.4. Кто управляет ресурсами

Ресурсом (файловым дескриптором) владеет **источник** (`JSONLSource`), а не потребитель и не «голый» генератор:

- Метод `JSONLSource.open()` оформлен как `@contextmanager`, открывает файл и оборачивает выдачу итератора в внутренний `with handle:` + `finally: self.last_closed = handle.closed`.
- При нормальном завершении чтения, при досрочном `break` (когда генератор приостановлен) и при исключении в коде потребителя дескриптор гарантированно закрывается в `__exit__`, а исключение потребителя **не подавляется**. Это подтверждено тестами `TestJSONLResourceLifecycle`.

### 3.5. Неизменяемость, копирование и устойчивый хеш

- Модели `Submission`, `AIDeclaration`, `Assignment`, `Evidence`, `Finding`, `AnalysisReport` объявлены с `@dataclass(frozen=True, slots=True)`, а все вложенные коллекции представлены кортежами (`tuple`), чтобы исключить мутацию через «поверхностную заморозку».
- Встроенная функция `hash()` в Python рандомизируется между запусками интерпретатора (`PYTHONHASHSEED`) и непригодна для устойчивой идентификации. В проекте используется `SHA-256` от канонического UTF-8 JSON (`sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False`), благодаря чему хеш не зависит от порядка ключей входного словаря, но фиксирует любые изменения содержимого.

### 3.6. Расширение третьим анализатором без изменения центрального сервиса

Центральный `AnalysisService` зависит только от `SubmissionRepository` и `AnalyzerRegistry` и не содержит ветвлений `if/elif` по классам анализаторов. Третий анализатор `AIDeclarationAnalyzer` вынесен в отдельный модуль `src/school_lab/extensions.py` и подключается исключительно через регистрацию:

```python
registry.register("ai_declaration", AIDeclarationAnalyzer)
report = analysis_service.run(submission_id, "ai_declaration", context)
```

---

## 4. Команды проверки и демонстрация работы

### 4.1. Сборка wheel, установка в чистое окружение и запуск тестов

```powershell
python -m pip wheel --no-build-isolation --no-deps . -w dist
python -m venv .venv_clean
.\.venv_clean\Scripts\python -m pip install --no-deps --force-reinstall dist\school_lab-0.1.0-py3-none-any.whl
.\.venv_clean\Scripts\python -m unittest discover -s tests -v
```

Результат: **44 теста из 44 пройдены за 0.054 с** в полностью изолированном окружении `.venv_clean` без `PYTHONPATH` и без сторонних пакетов.

### 4.2. Успешный импорт (`data/submissions.jsonl`)

Команда:

```powershell
school-lab import data/submissions.jsonl
```

Фактический вывод (`exit code = 0`, `stderr` пуст):

```json
{"accepted": ["sub-001", "sub-002", "sub-003", "sub-004", "sub-005", "sub-006", "sub-007", "sub-008", "sub-009", "sub-010", "sub-011", "sub-012"], "duplicate": [], "errors": []}
```

### 4.3. Конфликтный и смешанный импорт (`data/mixed_submissions.jsonl`)

Файл содержит: строку 1 (`sub-001`, валидна), строку 2 (битый JSON `{broken`), строку 3 (точный дубликат `sub-001`), строку 4 (тот же `sub-001`, но с изменённым `text` — конфликт), строку 5 (`sub-002`, валидна).

Команда:

```powershell
school-lab import data/mixed_submissions.jsonl
```

Фактический вывод (`exit code = 1`, `stderr` пуст):

```json
{"accepted": ["sub-001", "sub-002"], "duplicate": ["sub-001"], "errors": [{"line_no": 2, "code": "invalid_json", "field": "json", "message": "Ошибка разбора JSON около столбца 2"}, {"line_no": 4, "code": "conflict", "field": "submission_id", "message": "Сдача с тем же submission_id уже существует с другим содержимым; для новой версии требуется новый submission_id"}]}
```

Импорт не остановился на строке 2, дубликат на строке 3 не увеличил число сдач, а конфликт на строке 4 не перезаписал исходную версию `sub-001`.

### 4.4. Импорт файла с ошибками формата и схемы (`data/invalid_submissions.jsonl`)

Команда:

```powershell
school-lab import data/invalid_submissions.jsonl
```

Результат (`exit code = 1`): `accepted: []`, `duplicate: []`, `errors` содержит 12 объяснимых ошибок для строк `1..12` (`invalid_json` на синтаксисе/повторе ключа/`NaN`, `schema_error` на `schema_version=true`, пустом `student_id`, наивном `submitted_at`, неизвестном поле, пустых `text`/`code`, неполной `ai_declaration`, строке `"false"` вместо `bool`, числовом `code`, а также `unsupported_version` на `schema_version=2`).

### 4.5. Сквозной анализ корпуса (`school-lab analyze`)

Команда:

```powershell
school-lab analyze data/submissions.jsonl --assignments data/assignments.json --analyzer all
```

Результат (`exit code = 0`): принято 12 сдач, сформировано и провалидировано 24 отчёта (`length` и `template` для каждой сдачи), `analysis_errors: []`.

Пример отчёта `TemplateAnalyzer` для `sub-001`:

```json
{
  "submission_id": "sub-001",
  "analyzer_id": "template",
  "analyzer_version": "1.0",
  "findings": [
    {
      "kind": "similarity",
      "score": null,
      "evidence": [
        {"submission_id": "sub-001", "field": "code", "start_line": 1, "end_line": 1}
      ],
      "explanation": "Найдены точные блоки разрешённого шаблона задания: 1. Совпадение с разрешённым шаблоном допустимо и не является основанием для санкций."
    }
  ],
  "review_required": false
}
```

---

## 5. Измерения и обоснование

Замеры выполнены на корпусе из **5 000 синтетических сдач** (Python 3.12.3, `time.perf_counter`, `tracemalloc`) в чистом окружении `.venv_clean`:

| Измеряемый сценарий (N = 5 000) | Время / Память | Пропускная способность / Эффект |
|---|---|---|
| Импорт через `JSONLSource` (`decode_json` + `parse_submission` + `SHA-256` + `repo.add`) | `0.2479 с` | `20 166.5 сдач/с` |
| Импорт через `InMemorySource` (с глубоким копированием записей) | `0.2537 с` | `19 706.1 сдач/с` |
| Анализ `LengthAnalyzer` через `AnalysisService` (включая `validate_report`) | `0.5993 с` | `8 343.7 отчётов/с` |
| Анализ `TemplateAnalyzer` через `AnalysisService` (включая `validate_report`) | `0.5483 с` | `9 118.6 отчётов/с` |
| Пиковая память при построчном чтении `JSONLSource` | `56.1 KiB` | Базовый потоковый режим |
| Пиковая память при материализации `list(records)` из того же файла | `9 216.7 KiB` | В **164×** больше пиковой памяти |
| Пиковая память 5 000 моделей `@dataclass(frozen=True, slots=True)` | `870.6 KiB` | Экономия **28.5%** относительно обычных dataclass |
| Пиковая память 5 000 моделей `@dataclass(frozen=True)` без `slots` | `1 217.4 KiB` | Накладные расходы `__dict__` на экземпляр |

**Выводы по измерениям:**
1. Построчный генератор внутри контекстного менеджера `JSONLSource` удерживает пиковое потребление памяти на чтении константным (~56 KiB вместо ~9.2 MiB при `list()`), что критично для больших JSONL-корпусов.
2. Использование `slots=True` на доменных моделях `Submission` и `AIDeclaration` снижает память примерно на 28.5% и дополнительно запрещает случайное добавление произвольных атрибутов экземплярам.
3. Полный цикл валидации и пограничной проверки отчётов работает со скоростью свыше 8 000 операций/с, не создавая узкого места в синхронной архитектуре ЛР 1.

---

## 6. Известные ограничения

1. **In-memory хранение:** состояние `InMemorySubmissionRepository` живёт только в рамках одного процесса и теряется после завершения CLI; постоянное хранение запланировано для последующих лабораторных.
2. **Синхронность и атомарность:** последовательность `repository.get(...)` → `repository.add(...)` не атомарна при многопоточном или многопроцессном доступе; конкурентная обработка и транзакционные ограничения вынесены в ЛР 3.
3. **Атомарность импорта:** импорт атомарен на уровне одной записи, а не всего файла (корректные строки, принятые до ошибки, остаются в репозитории).
4. **Ограничения базовых анализаторов:** `LengthAnalyzer` оценивает только объём, а `TemplateAnalyzer` выполняет точное построчное сравнение без нормализации пробелов, нечёткого сходства или AST-анализа; сдаваемый код никогда не исполняется.
5. **Изоляция плагинов:** проверка `validate_report` контролирует структуру и инварианты возвращённого отчёта, но не изолирует сторонний Python-код на уровне прав процесса ОС.
6. **Лимит размера строки:** в текущей реализации `JSONLSource` не ограничивает максимальную длину одной строки недоверенного файла — перед эксплуатацией в production следует добавить ограничение на размер читаемой строки.
