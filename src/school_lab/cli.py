from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from school_lab.analyzers import build_default_registry
from school_lab.errors import AnalysisFailure, QueueFullError, SubmissionError
from school_lab.evaluation import (
    check_family_leakage,
    evaluate_method,
    load_labeled_pairs,
    select_threshold,
)
from school_lab.executor import run_batch_jobs
from school_lab.features import stream_submission_features
from school_lab.models import AnalysisContext
from school_lab.parsing import load_assignments
from school_lab.reliability import (
    ReliablePipelineRunner,
    RetryPolicy,
    StructuredEventLogger,
    build_diagnostic_report,
    build_student_feedback,
    record_teacher_decision,
)
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import AnalysisService, SubmissionService, import_source
from school_lab.similarity import SimilarityIndex
from school_lab.sources import JSONLSource
from school_lab.storage import SQLiteLabStorage, restore_sqlite_backup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="school-lab",
        description="Приём, валидация и анализ учебных сдач (Python Core)",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    import_cmd = subcommands.add_parser(
        "import",
        help="Импортировать сдачи из JSONL-файла и вывести JSON-отчёт",
    )
    import_cmd.add_argument("path", type=Path, help="Путь к JSONL-файлу со сдачами")

    submit_cmd = subcommands.add_parser(
        "submit",
        help="Принять сдачи из JSONL и сохранить их в SQLite-хранилище",
    )
    submit_cmd.add_argument("path", type=Path, help="Путь к JSONL-файлу со сдачами")
    submit_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")

    analyze_cmd = subcommands.add_parser(
        "analyze",
        help="Запустить зарегистрированные анализаторы (in-memory либо пакетно с SQLite)",
    )
    analyze_cmd.add_argument("path", type=Path, nargs="?", default=None, help="Путь к JSONL-файлу со сдачами")
    analyze_cmd.add_argument(
        "--assignments",
        type=Path,
        required=True,
        help="Путь к JSON-файлу с описанием заданий (assignments.json)",
    )
    analyze_cmd.add_argument(
        "--analyzer",
        default="all",
        help="Имя анализатора из реестра (length, template или all)",
    )
    analyze_cmd.add_argument("--db", type=Path, default=None, help="Путь к SQLite для сохранения заданий и отчётов")
    analyze_cmd.add_argument("--submission-id", default=None, help="Запустить анализ только для указанного submission_id")
    analyze_cmd.add_argument("--idempotency-key", default=None, help="Ключ идемпотентности (для одного задания)")
    analyze_cmd.add_argument("--concurrency", type=int, default=3, help="Ограничение числа параллельных воркеров")
    analyze_cmd.add_argument("--queue-limit", type=int, default=64, help="Максимальный размер очереди заданий")
    analyze_cmd.add_argument("--timeout", type=float, default=5.0, help="Тайм-аут одного задания в секундах")

    status_cmd = subcommands.add_parser(
        "status",
        help="Показать сохранённые статусы заданий анализа из SQLite",
    )
    status_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")
    status_cmd.add_argument("--job-id", default=None, help="Фильтр по job_id")
    status_cmd.add_argument("--submission-id", default=None, help="Фильтр по submission_id")

    report_cmd = subcommands.add_parser(
        "report",
        help="Показать сохранённые отчёты анализа из SQLite",
    )
    report_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")
    report_cmd.add_argument("--job-id", default=None, help="Найти отчёт по job_id")
    report_cmd.add_argument("--report-id", default=None, help="Найти отчёт по report_id")
    report_cmd.add_argument("--submission-id", default=None, help="Показать все отчёты для submission_id")

    eval_cmd = subcommands.add_parser(
        "evaluate",
        help="Сравнить token и AST методы сходства на размеченном корпусе (tuning/evaluation)",
    )
    eval_cmd.add_argument("path", type=Path, help="Путь к JSONL-корпусу сдач")
    eval_cmd.add_argument("--assignments", type=Path, required=True, help="Путь к assignments.json")
    eval_cmd.add_argument("--metadata", type=Path, required=True, help="Путь к corpus_metadata.json")
    eval_cmd.add_argument("--pairs", type=Path, required=True, help="Путь к labeled_pairs.json")

    pipe_cmd = subcommands.add_parser(
        "run-pipeline",
        help="Запустить или возобновить устойчивый CLI-конвейер по SQLite-журналу",
    )
    pipe_cmd.add_argument("path", type=Path, nargs="?", default=None, help="Необязательный JSONL для предварительного импорта")
    pipe_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")
    pipe_cmd.add_argument("--assignments", type=Path, required=True, help="Путь к assignments.json")
    pipe_cmd.add_argument("--analyzer", default="all", help="Имя анализатора (length, template или all)")
    pipe_cmd.add_argument("--max-attempts", type=int, default=3, help="Максимум попыток для transient-ошибок")
    pipe_cmd.add_argument("--correlation-id", default=None, help="Идентификатор корреляции для структурированных логов")

    diag_cmd = subcommands.add_parser(
        "diagnostics",
        help="Вывести диагностический отчёт по заданиям и попыткам из SQLite",
    )
    diag_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")

    decide_cmd = subcommands.add_parser(
        "decide",
        help="Сохранить ручное решение преподавателя (TeacherDecision) по отчёту",
    )
    decide_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")
    decide_cmd.add_argument("--report-id", required=True, help="Идентификатор отчёта AnalysisReport")
    decide_cmd.add_argument("--teacher-id", required=True, help="Идентификатор преподавателя")
    decide_cmd.add_argument(
        "--outcome",
        required=True,
        choices=["no_issue", "needs_clarification", "policy_violation"],
        help="Итоговое решение преподавателя",
    )
    decide_cmd.add_argument("--rationale", default="", help="Обоснование решения (обязательно при policy_violation)")

    decisions_cmd = subcommands.add_parser(
        "decisions",
        help="Показать историю преподавательских решений по отчёту",
    )
    decisions_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")
    decisions_cmd.add_argument("--report-id", default=None, help="Фильтр по report_id")

    feedback_cmd = subcommands.add_parser(
        "feedback",
        help="Показать студенческий отчёт и разрешённую обратную связь преподавателя",
    )
    feedback_cmd.add_argument("--db", type=Path, required=True, help="Путь к файлу SQLite")
    feedback_cmd.add_argument("--submission-id", required=True, help="Идентификатор сдачи")

    backup_cmd = subcommands.add_parser(
        "backup",
        help="Создать резервную копию SQLite-базы",
    )
    backup_cmd.add_argument("--db", type=Path, required=True, help="Исходный файл SQLite")
    backup_cmd.add_argument("--out", type=Path, required=True, help="Путь к файлу резервной копии")

    restore_cmd = subcommands.add_parser(
        "restore",
        help="Восстановить SQLite-базу из резервной копии",
    )
    restore_cmd.add_argument("--backup", type=Path, required=True, help="Файл резервной копии")
    restore_cmd.add_argument("--db", type=Path, required=True, help="Целевой файл SQLite")
    return parser


def _run_import(path: Path) -> int:
    repository = InMemorySubmissionRepository()
    service = SubmissionService(repository)
    try:
        summary = import_source(JSONLSource(path), service)
    except (OSError, UnicodeError) as exc:
        print(
            json.dumps(
                {"code": "source_unavailable", "message": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(summary.to_dict(), ensure_ascii=False))
    return 1 if summary.errors else 0


def _run_analyze(path: Path, assignments_path: Path, analyzer_option: str) -> int:
    repository = InMemorySubmissionRepository()
    submission_service = SubmissionService(repository)
    registry = build_default_registry()
    analysis_service = AnalysisService(repository, registry)

    try:
        assignments = load_assignments(assignments_path)
        summary = import_source(JSONLSource(path), submission_service)
    except (OSError, UnicodeError, SubmissionError) as exc:
        print(
            json.dumps(
                {"code": "source_unavailable", "message": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    analyzer_names = (
        registry.names() if analyzer_option == "all" else (analyzer_option,)
    )
    reports: list[dict[str, object]] = []
    analysis_errors: list[dict[str, str]] = []

    for submission_id in summary.accepted:
        submission = repository.get(submission_id)
        if submission is None:
            continue
        assignment = assignments.get(submission.assignment_id)
        if assignment is None:
            analysis_errors.append(
                {
                    "submission_id": submission_id,
                    "message": f"Задание {submission.assignment_id!r} не найдено в {assignments_path}",
                }
            )
            continue
        context = AnalysisContext(assignment=assignment, submissions=repository)
        for analyzer_name in analyzer_names:
            try:
                report = analysis_service.run(submission_id, analyzer_name, context)
            except AnalysisFailure as exc:
                analysis_errors.append(
                    {
                        "submission_id": submission_id,
                        "analyzer": analyzer_name,
                        "message": str(exc),
                    }
                )
            else:
                reports.append(asdict(report))

    payload = {
        "import": summary.to_dict(),
        "reports": reports,
        "analysis_errors": analysis_errors,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 1 if (summary.errors or analysis_errors) else 0


def _run_evaluate(
    path: Path,
    assignments_path: Path,
    metadata_path: Path,
    pairs_path: Path,
) -> int:
    try:
        assignments = load_assignments(assignments_path)
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        pairs = load_labeled_pairs(pairs_path)
        errors_out: list[dict[str, object]] = []
        index = SimilarityIndex.from_stream(
            stream_submission_features(JSONLSource(path), assignments, errors_out=errors_out)
        )
    except (OSError, UnicodeError, json.JSONDecodeError, SubmissionError, AnalysisFailure) as exc:
        print(
            json.dumps(
                {"code": "source_unavailable", "message": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    leakage = check_family_leakage(metadata, pairs)
    if leakage:
        print(
            json.dumps(
                {"code": "family_leakage", "details": leakage},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1

    tuning = [pair for pair in pairs if pair.split == "tuning"]
    evaluation = [pair for pair in pairs if pair.split == "evaluation"]

    methods_out: dict[str, object] = {}
    for method in ("token", "ast"):
        threshold = select_threshold(index, tuning, method=method)  # type: ignore[arg-type]
        result = evaluate_method(index, evaluation, method=method, threshold=threshold)  # type: ignore[arg-type]
        methods_out[method] = asdict(result)

    print(
        json.dumps(
            {
                "indexed_submissions": len(index),
                "import_errors": errors_out,
                "methods": methods_out,
            },
            ensure_ascii=False,
        )
    )
    return 1 if errors_out else 0


def _run_submit(path: Path, db_path: Path) -> int:
    try:
        with SQLiteLabStorage(db_path) as storage:
            service = SubmissionService(storage)
            summary = import_source(JSONLSource(path), service)
    except (OSError, UnicodeError) as exc:
        print(
            json.dumps(
                {"code": "source_unavailable", "message": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(summary.to_dict(), ensure_ascii=False))
    return 1 if summary.errors else 0


def _run_analyze_persistent(
    path: Path | None,
    assignments_path: Path,
    analyzer_option: str,
    db_path: Path,
    submission_id: str | None,
    idempotency_key: str | None,
    concurrency: int,
    queue_limit: int,
    timeout: float,
) -> int:
    registry = build_default_registry()
    try:
        assignments = load_assignments(assignments_path)
    except (OSError, UnicodeError, SubmissionError) as exc:
        print(
            json.dumps({"code": "source_unavailable", "message": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2

    with SQLiteLabStorage(db_path) as storage:
        storage.recover_incomplete_jobs()
        if path is not None:
            try:
                import_source(JSONLSource(path), SubmissionService(storage))
            except (OSError, UnicodeError) as exc:
                print(
                    json.dumps({"code": "source_unavailable", "message": str(exc)}, ensure_ascii=False),
                    file=sys.stderr,
                )
                return 2

        if submission_id is not None:
            sub = storage.get(submission_id)
            if sub is None:
                print(
                    json.dumps({"code": "not_found", "message": f"Сдача {submission_id!r} не найдена"}, ensure_ascii=False),
                    file=sys.stderr,
                )
                return 1
            submissions = [sub]
        else:
            submissions = storage.list_submissions()

        analyzer_names = registry.names() if analyzer_option == "all" else (analyzer_option,)
        requests: list[tuple[str, str, AnalysisContext, str | None]] = []
        for sub in submissions:
            assignment = assignments.get(sub.assignment_id)
            if assignment is None:
                continue
            ctx = AnalysisContext(assignment=assignment, submissions=storage)
            for name in analyzer_names:
                key = idempotency_key if (len(submissions) == 1 and len(analyzer_names) == 1) else None
                requests.append((sub.submission_id, name, ctx, key))

        try:
            jobs, _ = run_batch_jobs(
                storage,
                registry,
                requests,
                concurrency_limit=concurrency,
                queue_limit=queue_limit,
                job_timeout=timeout,
                persistence=storage,
            )
        except (QueueFullError, SubmissionError, AnalysisFailure) as exc:
            err_payload = exc.to_dict() if isinstance(exc, SubmissionError) else {"code": type(exc).__name__, "message": str(exc)}
            print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
            return 1

    print(json.dumps({"jobs": [asdict(j) for j in jobs]}, ensure_ascii=False))
    has_errors = any(j.status != "succeeded" for j in jobs)
    return 1 if has_errors else 0


def _run_status(db_path: Path, job_id: str | None, submission_id: str | None) -> int:
    if not db_path.exists():
        print(
            json.dumps({"code": "source_unavailable", "message": f"База {db_path} не найдена"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    with SQLiteLabStorage(db_path) as storage:
        storage.recover_incomplete_jobs()
        if job_id is not None:
            job = storage.get_job(job_id)
            if job is None:
                print(
                    json.dumps({"code": "not_found", "message": f"Задание {job_id!r} не найдено"}, ensure_ascii=False),
                    file=sys.stderr,
                )
                return 1
            print(json.dumps(asdict(job), ensure_ascii=False))
            return 0
        jobs = storage.list_jobs(submission_id=submission_id)
    print(json.dumps({"jobs": [asdict(j) for j in jobs]}, ensure_ascii=False))
    return 0


def _run_report(
    db_path: Path,
    job_id: str | None,
    report_id: str | None,
    submission_id: str | None,
) -> int:
    if not db_path.exists():
        print(
            json.dumps({"code": "source_unavailable", "message": f"База {db_path} не найдена"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    with SQLiteLabStorage(db_path) as storage:
        if job_id is not None:
            rep = storage.get_report_by_job(job_id)
            if rep is None:
                print(
                    json.dumps({"code": "not_found", "message": f"Отчёт для job {job_id!r} не найден"}, ensure_ascii=False),
                    file=sys.stderr,
                )
                return 1
            print(json.dumps(asdict(rep), ensure_ascii=False))
            return 0
        if report_id is not None:
            rep = storage.get_report(report_id)
            if rep is None:
                print(
                    json.dumps({"code": "not_found", "message": f"Отчёт {report_id!r} не найден"}, ensure_ascii=False),
                    file=sys.stderr,
                )
                return 1
            print(json.dumps(asdict(rep), ensure_ascii=False))
            return 0
        reports = storage.list_reports(submission_id=submission_id)
    print(json.dumps({"reports": [asdict(r) for r in reports]}, ensure_ascii=False))
    return 0


def _run_pipeline(
    path: Path | None,
    db_path: Path,
    assignments_path: Path,
    analyzer_option: str,
    max_attempts: int,
    correlation_id: str | None,
) -> int:
    try:
        assignments = load_assignments(assignments_path)
    except (OSError, UnicodeError, SubmissionError) as exc:
        print(
            json.dumps({"code": "source_unavailable", "message": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2

    registry = build_default_registry()
    analyzer_names = registry.names() if analyzer_option == "all" else (analyzer_option,)
    event_logger = StructuredEventLogger(stream=sys.stderr)
    policy = RetryPolicy(max_attempts=max_attempts, base_backoff_sec=0.02, max_backoff_sec=0.2)

    with SQLiteLabStorage(db_path) as storage:
        if path is not None:
            try:
                import_source(JSONLSource(path), SubmissionService(storage))
            except (OSError, UnicodeError) as exc:
                print(
                    json.dumps({"code": "source_unavailable", "message": str(exc)}, ensure_ascii=False),
                    file=sys.stderr,
                )
                return 2

        items: list[tuple[str, str, AnalysisContext]] = []
        for sub in storage.list_submissions():
            assignment = assignments.get(sub.assignment_id)
            if assignment is None:
                continue
            ctx = AnalysisContext(assignment=assignment, submissions=storage)
            for name in analyzer_names:
                items.append((sub.submission_id, name, ctx))

        runner = ReliablePipelineRunner(
            storage,
            registry,
            retry_policy=policy,
            event_logger=event_logger,
        )
        result = runner.run(items, correlation_id=correlation_id)

    print(json.dumps(asdict(result), ensure_ascii=False))
    return 1 if result.failed_jobs else 0


def _run_diagnostics(db_path: Path) -> int:
    if not db_path.exists():
        print(
            json.dumps({"code": "source_unavailable", "message": f"База {db_path} не найдена"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    with SQLiteLabStorage(db_path) as storage:
        report = build_diagnostic_report(storage)
    print(json.dumps(report, ensure_ascii=False))
    return 0


def _run_decide(
    db_path: Path,
    report_id: str,
    teacher_id: str,
    outcome: str,
    rationale: str,
) -> int:
    if not db_path.exists():
        print(
            json.dumps({"code": "source_unavailable", "message": f"База {db_path} не найдена"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    try:
        with SQLiteLabStorage(db_path) as storage:
            decision = record_teacher_decision(
                storage,
                report_id=report_id,
                teacher_id=teacher_id,
                outcome=outcome,  # type: ignore[arg-type]
                rationale=rationale,
            )
    except (SubmissionError, AnalysisFailure) as exc:
        err = exc.to_dict() if isinstance(exc, SubmissionError) else {"code": "decision_error", "message": str(exc)}
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(asdict(decision), ensure_ascii=False))
    return 0


def _run_decisions(db_path: Path, report_id: str | None) -> int:
    if not db_path.exists():
        print(
            json.dumps({"code": "source_unavailable", "message": f"База {db_path} не найдена"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    with SQLiteLabStorage(db_path) as storage:
        decisions = storage.list_teacher_decisions(report_id=report_id)
    print(json.dumps({"decisions": [asdict(d) for d in decisions]}, ensure_ascii=False))
    return 0


def _run_feedback(db_path: Path, submission_id: str) -> int:
    if not db_path.exists():
        print(
            json.dumps({"code": "source_unavailable", "message": f"База {db_path} не найдена"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    try:
        with SQLiteLabStorage(db_path) as storage:
            payload = build_student_feedback(storage, submission_id)
    except AnalysisFailure as exc:
        print(json.dumps({"code": "not_found", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _run_backup(db_path: Path, out_path: Path) -> int:
    if not db_path.exists():
        print(
            json.dumps({"code": "source_unavailable", "message": f"База {db_path} не найдена"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    with SQLiteLabStorage(db_path) as storage:
        saved = storage.backup_to(out_path)
    print(json.dumps({"status": "backed_up", "backup_path": str(saved)}, ensure_ascii=False))
    return 0


def _run_restore(backup_path: Path, db_path: Path) -> int:
    try:
        restored = restore_sqlite_backup(backup_path, db_path)
    except (OSError, FileNotFoundError) as exc:
        print(
            json.dumps({"code": "source_unavailable", "message": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    print(json.dumps({"status": "restored", "database_path": str(restored)}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run CLI and return explicit exit code (0=ok, 1=row/analysis errors, 2=source error)."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "import":
        return _run_import(args.path)
    if args.command == "submit":
        return _run_submit(args.path, args.db)
    if args.command == "analyze":
        if args.db is not None:
            return _run_analyze_persistent(
                args.path,
                args.assignments,
                args.analyzer,
                args.db,
                args.submission_id,
                args.idempotency_key,
                args.concurrency,
                args.queue_limit,
                args.timeout,
            )
        if args.path is None:
            print(
                json.dumps({"code": "invalid_args", "message": "Укажите путь к JSONL либо --db"}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2
        return _run_analyze(args.path, args.assignments, args.analyzer)
    if args.command == "status":
        return _run_status(args.db, args.job_id, args.submission_id)
    if args.command == "report":
        return _run_report(args.db, args.job_id, args.report_id, args.submission_id)
    if args.command == "evaluate":
        return _run_evaluate(args.path, args.assignments, args.metadata, args.pairs)
    if args.command == "run-pipeline":
        return _run_pipeline(
            args.path,
            args.db,
            args.assignments,
            args.analyzer,
            args.max_attempts,
            args.correlation_id,
        )
    if args.command == "diagnostics":
        return _run_diagnostics(args.db)
    if args.command == "decide":
        return _run_decide(args.db, args.report_id, args.teacher_id, args.outcome, args.rationale)
    if args.command == "decisions":
        return _run_decisions(args.db, args.report_id)
    if args.command == "feedback":
        return _run_feedback(args.db, args.submission_id)
    if args.command == "backup":
        return _run_backup(args.db, args.out)
    if args.command == "restore":
        return _run_restore(args.backup, args.db)
    return 2


def cli_entry() -> None:
    """Console script entry point registered in pyproject.toml."""
    raise SystemExit(main())


if __name__ == "__main__":
    cli_entry()
