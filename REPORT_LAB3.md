# Отчёт по лабораторной работе № 3

Работа выполнена по траектории Python Core (основной уровень, этапы А и Б) в среде Python 3.12.3 на стандартной библиотеке (`asyncio`, `concurrent.futures`, `sqlite3`, `threading`).

Промежуточный этап отмечен тегом `lab-3-stage-a`, итоговый — `lab-3`.

## Выполненные требования

На этапе А реализованы:
- неизменяемая модель `AnalysisJob` (`job_id`, `submission_id`, `submission_hash`, `analyzer_id`, `config_hash`, `status`, `attempt_no`, `created_at`, `started_at`, `finished_at`, `idempotency_key`, `report_id`, `error_code`, `error_message`);
- ограниченный исполнитель `BoundedJobExecutor` (`src/school_lab/executor.py`) с разделением `submit` и выполнения, лимитами `concurrency_limit` и `queue_limit` (при переполнении — `QueueFullError`, исходная сдача сохраняется);
- тайм-аут каждого задания (`timed_out`), отмена до старта (`queued → cancelled`) и во время выполнения (`running → cancelled` без проглатывания `asyncio.CancelledError`), а также корректное закрытие пула и воркеров в `shutdown()`;
- политика `collect-errors` (ошибка одного задания не теряет остальные результаты) и тестовый адаптер `ControllableAnalyzer` на `threading.Event` и `threading.Barrier`.

На этапе Б добавлены:
- интерфейс `LabStorage` (`Protocol`) и две реализации в `src/school_lab/storage.py`: `InMemoryLabStorage` и `SQLiteLabStorage` (`sqlite3`, `PRAGMA foreign_keys = ON`, `WAL`);
- поддержка `idempotency_key` (повтор с теми же `submission_hash`, `analyzer_id` и `config_hash` возвращает прежний `job`, другая нагрузка — `conflict`, повтор после `failed` с новым ключом увеличивает `attempt_no` с сохранением истории);
- атомарная запись статуса `succeeded` и `AnalysisReport` в `complete_job_with_report` с `ROLLBACK` при ошибке сохранения;
- восстановление незавершённых заданий после перезапуска (`queued`/`running → failed` с кодом `interrupted_on_restart`);
- команды CLI `submit`, `analyze --db`, `status` и `report`, сохраняющие и читающие состояние между процессами.

## Переходы состояний, транзакции и модель конкурентности

Жизненный цикл задания: `queued → running → succeeded | failed | timed_out | cancelled`. При отмене до старта происходит переход `queued → cancelled`, а при восстановлении после перезапуска — `queued | running → failed` (`interrupted_on_restart`).

Граница транзакции в `SQLiteLabStorage.complete_job_with_report` объединяет вставку в таблицу `reports` и обновление строки в `jobs` (`BEGIN IMMEDIATE ... COMMIT`), поэтому статус `succeeded` без сохранённого отчёта невозможен.

Синхронные анализаторы из ЛР 1–2 адаптированы через `asyncio` и `ThreadPoolExecutor`: доменная модель остаётся синхронной, а очередь, тайм-ауты и отмена управляются в event loop. Для CPU-замеров в отдельных процессах добавлена сериализуемая функция `cpu_heavy_analysis_task` под `ProcessPoolExecutor`.

## Измерения конкурентных режимов

Замеры выполнены в Python 3.12.3 (Windows, медиана по 3 прогонам) на двух моделях нагрузки:
- задерживающийся источник: 24 задания из `corpus_submissions.jsonl` с задержкой 30 мс на задание;
- CPU-нагрузка: 12 сдач из `submissions.jsonl`, по 60 циклов `tokenize` + `ast.parse` + нормализация на каждую сдачу.

| Нагрузка и режим | Wall time (с) | Throughput | Ошибки | Ускорение |
|---|---:|---:|---:|---:|
| I/O-задержка (24 задания, 30 мс): последовательно (`concurrency=1`) | `0.8633` | `27.80 зад./с` | `0` | `1.00×` |
| I/O-задержка (24 задания, 30 мс): потоки (`concurrency=4`) | `0.2290` | `104.81 зад./с` | `0` | `3.77×` |
| CPU-анализ (12 задач × 60 циклов): последовательно | `0.3132` | `38.31 зад./с` | `0` | `1.00×` |
| CPU-анализ (12 задач × 60 циклов): `ThreadPoolExecutor(4)` | `0.3094` | `38.79 зад./с` | `0` | `1.01×` |
| CPU-анализ (12 задач × 60 циклов): `ProcessPoolExecutor(4)` | `0.6648` | `18.05 зад./с` | `0` | `0.47×` |

На I/O-задержке потоки дают ускорение 3.77×, так как ожидание освобождает GIL.

На короткой CPU-нагрузке (~0.31 с) потоки не дают выигрыша из-за GIL (1.01×), а 4 процесса на Windows (`spawn`) проигрывают последовательному запуску (0.47×), так как накладные расходы на запуск процессов и сериализацию превышают время самих расчётов. `ProcessPoolExecutor` оправдан только на более длительных CPU-пакетах.

## Команды проверки и ограничения

```powershell
python -m unittest discover -s tests -v
school-lab submit data/submissions.jsonl --db state.db
school-lab analyze --db state.db --assignments data/assignments.json --submission-id sub-001 --analyzer length --idempotency-key key-1
school-lab status --db state.db --submission-id sub-001
school-lab report --db state.db --submission-id sub-001
```

Все 74 теста пройдены (`OK`), включая 20 заданий с лимитом 3, переполнение очереди, отмену, тайм-аут, rollback в `InMemoryLabStorage` и `SQLiteLabStorage`, повтор/конфликт `idempotency_key` и чтение результатов в новом процессе CLI.

Среди ограничений остаются кооперативный характер отмены для синхронных потоков, однопроцессная очередь заданий в памяти и локальная модель SQLite без распределённых блокировок.
