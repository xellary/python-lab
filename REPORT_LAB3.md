# Отчёт по лабораторной работе № 3

Работа выполнена по траектории Python Core (основной уровень, этапы А и Б) в среде Python 3.12.3 (Windows PowerShell 5.1) на стандартной библиотеке (`asyncio`, `concurrent.futures`, `sqlite3`, `threading`). Промежуточный этап отмечен тегом `lab-3-stage-a`, итоговый — `lab-3`.

## Выполненные требования

На этапе А добавлена неизменяемая модель `AnalysisJob` (`job_id`, `submission_id`, `submission_hash`, `analyzer_id`, `config_hash`, `status`, `attempt_no`, `created_at`, `started_at`, `finished_at`, `idempotency_key`, `report_id`, `error_code`, `error_message`) и ограниченный исполнитель `BoundedJobExecutor` (`src/school_lab/executor.py`). Постановка задания (`submit`) отделена от его выполнения воркерами. Число одновременно выполняемых анализаторов ограничено `concurrency_limit`, размер очереди — `queue_limit` (при переполнении выбрасывается `QueueFullError`, исходная сдача в хранилище не затрагивается). Поддерживаются тайм-аут каждого задания (`timed_out`), отмена до старта (`queued → cancelled`) и во время выполнения (`running → cancelled` без проглатывания `asyncio.CancelledError`), а также корректное закрытие пула потоков и остановка всех воркеров в `shutdown()`. Принята политика `collect-errors`: ошибка одного задания переводит его в `failed`, не теряя результаты остальных. Для детерминированных тестов реализован `ControllableAnalyzer` на `threading.Event` и `threading.Barrier`.

На этапе Б добавлен интерфейс `LabStorage` (`Protocol`) и две его реализации в `src/school_lab/storage.py`: `InMemoryLabStorage` и `SQLiteLabStorage` (`sqlite3`, `PRAGMA foreign_keys = ON`, `WAL`). Обе сохраняют `Submission`, `AnalysisJob` и `AnalysisReport`, поддерживают `idempotency_key` (повтор с теми же `submission_hash`, `analyzer_id` и `config_hash` возвращает прежний `job`, с другой нагрузкой — `conflict`), повторный запуск после `failed` с новым ключом и увеличением `attempt_no` при сохранении истории, а также восстановление незавершённых заданий (`queued`/`running → failed` с кодом `interrupted_on_restart`) после перезапуска. Сохранение статуса `succeeded` и отчёта `AnalysisReport` выполняется атомарно в `complete_job_with_report` (`BEGIN IMMEDIATE ... COMMIT` в SQLite и откат снимка в памяти): при ошибке сохранения происходит `ROLLBACK`, исключающий статус `succeeded` без отчёта. CLI расширен командами `submit`, `analyze --db`, `status` и `report`, которые сохраняют и читают состояние между отдельными процессами.

## Переходы состояний, транзакции и модель конкурентности

Жизненный цикл задания проходит через переходы `queued → running → succeeded | failed | timed_out | cancelled`, а также `queued → cancelled` при отмене до старта и `queued | running → failed` (`interrupted_on_restart`) при восстановлении после аварийного завершения процесса. Граница транзакции в `SQLiteLabStorage.complete_job_with_report` охватывает вставку строки в таблицу `reports` и обновление строки в `jobs` (`status='succeeded'`, `report_id`, `finished_at`): либо фиксируются обе записи, либо выполняется `ROLLBACK`.

Для адаптации синхронных анализаторов из ЛР 1–2 выбран `asyncio` в связке с `ThreadPoolExecutor`: это позволяет не переписывать доменную модель на `async`, держать ограниченную `asyncio.Queue`, управлять тайм-аутами и отменой в event loop и гарантированно освобождать потоки на выходе. Для тяжёлого CPU-анализа в отдельном процессе предусмотрена сериализуемая функция `cpu_heavy_analysis_task` под `ProcessPoolExecutor`.

## Измерения конкурентных режимов

Замеры выполнены в Python 3.12.3 (Windows, медиана по 3 прогонам) на двух моделях нагрузки: задерживающийся источник (24 задания из `corpus_submissions.jsonl` с управляемой задержкой 30 мс на задание) и CPU-нагрузка (12 сдач из `submissions.jsonl`, по 60 циклов `tokenize` + `ast.parse` + нормализация на каждую сдачу).

| Нагрузка и режим | Wall time (с) | Throughput | Ошибки | Ускорение |
|---|---:|---:|---:|---:|
| I/O-задержка (24 задания, 30 мс): последовательно (`concurrency=1`) | `0.8633` | `27.80 зад./с` | `0` | `1.00×` |
| I/O-задержка (24 задания, 30 мс): потоки (`concurrency=4`) | `0.2290` | `104.81 зад./с` | `0` | `3.77×` |
| CPU-анализ (12 задач × 60 циклов): последовательно | `0.3132` | `38.31 зад./с` | `0` | `1.00×` |
| CPU-анализ (12 задач × 60 циклов): `ThreadPoolExecutor(4)` | `0.3094` | `38.79 зад./с` | `0` | `1.01×` |
| CPU-анализ (12 задач × 60 циклов): `ProcessPoolExecutor(4)` | `0.6648` | `18.05 зад./с` | `0` | `0.47×` |

На I/O-задержке потоки дают ускорение 3.77×, так как ожидание освобождает GIL. На короткой CPU-нагрузке (~0.31 с) потоки не ускоряют вычисления из-за GIL (1.01×), а 4 процесса на Windows (`spawn`) оказываются медленнее последовательного запуска (0.47×), поскольку накладные расходы на старт процессов и сериализацию превышают время самих расчётов. Использование `ProcessPoolExecutor` оправдано только на длительных CPU-пакетах, где вычисления заметно больше стоимости запуска воркеров.

## Команды проверки и ограничения

```powershell
python -m unittest discover -s tests -v
school-lab submit data/submissions.jsonl --db state.db
school-lab analyze --db state.db --assignments data/assignments.json --submission-id sub-001 --analyzer length --idempotency-key key-1
school-lab status --db state.db --submission-id sub-001
school-lab report --db state.db --submission-id sub-001
```

Все 74 теста пройдены (`OK`), включая 20 заданий с лимитом 3, переполнение очереди, отмену, тайм-аут, rollback в `InMemoryLabStorage` и `SQLiteLabStorage`, повтор/конфликт `idempotency_key` и чтение результатов в новом процессе CLI.

Среди ограничений остаются кооперативный характер отмены для синхронных потоков (поток Python нельзя принудительно убить без проверки флага отмены), однопроцессная очередь заданий в памяти и ориентация SQLite на локальное одноузловое использование без распределённых блокировок.
