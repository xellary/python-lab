from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from school_lab.analyzers import build_default_registry
from school_lab.errors import AnalysisFailure, SubmissionError
from school_lab.models import AnalysisContext
from school_lab.parsing import load_assignments
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import AnalysisService, SubmissionService, import_source
from school_lab.sources import JSONLSource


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

    analyze_cmd = subcommands.add_parser(
        "analyze",
        help="Импортировать сдачи из JSONL и запустить зарегистрированные анализаторы",
    )
    analyze_cmd.add_argument("path", type=Path, help="Путь к JSONL-файлу со сдачами")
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


def main(argv: list[str] | None = None) -> int:
    """Run CLI and return explicit exit code (0=ok, 1=row/analysis errors, 2=source error)."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "import":
        return _run_import(args.path)
    if args.command == "analyze":
        return _run_analyze(args.path, args.assignments, args.analyzer)
    return 2


def cli_entry() -> None:
    """Console script entry point registered in pyproject.toml."""
    raise SystemExit(main())


if __name__ == "__main__":
    cli_entry()
