# Отчёт по лабораторной работе № 4

Работа выполнена по траектории Python Core (основной уровень, этапы А и Б) в среде Python 3.12.3 на стандартной библиотеке.

Промежуточный этап отмечен тегом `lab-4-stage-a`, итоговый релиз — тегами `lab-4` и `release-1.0` (версия пакета `1.0.0`).

## Выполненные требования

На этапе А реализованы:
- разделение ошибок на постоянные (`PermanentError`, без автоповторов) и временные (`TransientError`, `TimeoutError`) в `errors.py`;
- `RetryPolicy` (`reliability.py`) с параметрами `max_attempts`, `base_backoff_sec`, `max_backoff_sec`, `jitter_ratio` и подменяемыми `rng` и `sleep_fn` для детерминированных тестов;
- `StructuredEventLogger`, выводящий JSON-логи (`correlation_id`, `job_id`, `attempt_no`, `status`, `duration_ms`, `error_code`, `analyzer_version`) с маскировкой секретов и без записи исходного кода сдач;
- `ReliablePipelineRunner` с восстановлением CLI-конвейера по SQLite-журналу (`job_attempts` и контрольные точки завершённых `jobs`), диагностическим отчётом и изоляцией падающих плагинов;
- идемпотентная запись канонического отчёта в `complete_job_with_report` (не более одного канонического отчёта на `job_id`).

На этапе Б добавлены:
- модель `TeacherDecision` (`decision_id`, `report_id`, `teacher_id`, `outcome`, `rationale`, `created_at`), отделённая от `AnalysisReport`, с обязательным `rationale` при `policy_violation` и append-only историей в таблице `teacher_decisions` (анализаторы не создают решения автоматически);
- команды CLI `run-pipeline`, `diagnostics`, `decide`, `decisions`, `feedback`, `backup` и `restore` (`sqlite3.Connection.backup`);
- пример конфигурации `config.example.json` без секретов и контрактный тест подключения нового плагина `MaxLineLengthPlugin`.

## Схема данных, переходы job и сценарии отказов

В `SQLiteLabStorage` (`PRAGMA foreign_keys = ON`, `WAL`) хранятся пять таблиц: `submissions`, `jobs` (`UNIQUE(idempotency_key)`), `job_attempts`, `reports` (`UNIQUE(job_id)`) и `teacher_decisions`.

Переходы состояния задания: `queued → running → succeeded | failed | timed_out | cancelled`, при отмене до старта `queued → cancelled`, а при восстановлении после аварийного завершения `queued | running → failed` (`interrupted_on_restart`).

В тестах (`test_reliability.py`, `test_release.py`) проверены:
- отказ без повторов на `PermanentError` и повторы до `max_attempts` с детерминированными задержками (`0.125 с`, `0.25 с` при `base=0.1`, `jitter=0.5`, `rng=0.5`) на `TransientError`;
- остановка после вычисления до сохранения: после перезапуска незавершённая попытка переводится в `failed`, история сохраняется и повторный запуск создаёт один канонический отчёт;
- остановка после сохранения до подтверждения: повторный запуск видит завершённый `job` в SQLite и пропускает его (`skipped_completed`) без дублирования отчёта;
- отсутствие исходного кода и секретов (`token=`, `password=`, `Bearer `) в логах и диагностике.

## Проверка воспроизводимости релиза `1.0.0`

Собран wheel `school_lab-1.0.0-py3-none-any.whl` и выполнена установка в чистое виртуальное окружение вне исходного каталога (`%TEMP%\school_lab_release_check`):

```powershell
python -m pip wheel --no-build-isolation --no-deps . -w dist
python -m venv C:\Temp\school_lab_check\venv
C:\Temp\school_lab_check\venv\Scripts\python.exe -m pip install --no-deps dist\school_lab-1.0.0-py3-none-any.whl
school-lab run-pipeline data\submissions.jsonl --db state.db --assignments data\assignments.json --analyzer length --correlation-id rel-1
school-lab decide --db state.db --report-id <report_id> --teacher-id teacher-01 --outcome no_issue --rationale "Проверено, замечаний нет"
school-lab backup --db state.db --out backup.db
school-lab restore --backup backup.db --db restored.db
school-lab diagnostics --db restored.db
school-lab feedback --db restored.db --submission-id sub-003
```

Во внешнем окружении пакет установился без сторонних зависимостей, `run-pipeline` обработал 12 сдач за `10.133 мс` (`succeeded: 12`, `total_retries: 0`), `backup`/`restore` перенесли базу в `restored.db`, а `feedback` вернул отчёт `sub-003`, `ai_declaration` и решение `teacher-01`.

Полный набор из 80 тестов (`python -m unittest discover -s tests`) пройден без ошибок (`2.659 с`).

## Ограничения прототипа

Проект является учебным прототипом, а не production-системой:
- рассчитан на локальный одноузловой масштаб с файлом SQLite и однопроцессной очередью;
- не содержит аутентификации и разграничения прав доступа (команды преподавателя и студента разделены только на уровне CLI);
- не выполняет сдаваемый код в изолированной песочнице (код анализируется только как текст и AST);
- не выносит автоматических санкций — выводы анализаторов служат только основаниями для ручного решения преподавателя.
