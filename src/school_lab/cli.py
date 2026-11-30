from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from school_lab.analyzers import build_default_registry
from school_lab.errors import AnalysisFailure, SubmissionError
from school_lab.evaluation import (
    check_family_leakage,
    evaluate_method,
    load_labeled_pairs,
    select_threshold,
)
from school_lab.features import stream_submission_features
from school_lab.models import AnalysisContext
from school_lab.parsing import load_assignments
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import AnalysisService, SubmissionService, import_source
from school_lab.similarity import SimilarityIndex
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

    eval_cmd = subcommands.add_parser(
        "evaluate",
        help="Сравнить token и AST методы сходства на размеченном корпусе (tuning/evaluation)",
    )
    eval_cmd.add_argument("path", type=Path, help="Путь к JSONL-корпусу сдач")
    eval_cmd.add_argument("--assignments", type=Path, required=True, help="Путь к assignments.json")
    eval_cmd.add_argument("--metadata", type=Path, required=True, help="Путь к corpus_metadata.json")
    eval_cmd.add_argument("--pairs", type=Path, required=True, help="Путь к labeled_pairs.json")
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


def main(argv: list[str] | None = None) -> int:
    """Run CLI and return explicit exit code (0=ok, 1=row/analysis errors, 2=source error)."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "import":
        return _run_import(args.path)
    if args.command == "analyze":
        return _run_analyze(args.path, args.assignments, args.analyzer)
    if args.command == "evaluate":
        return _run_evaluate(args.path, args.assignments, args.metadata, args.pairs)
    return 2


def cli_entry() -> None:
    """Console script entry point registered in pyproject.toml."""
    raise SystemExit(main())


if __name__ == "__main__":
    cli_entry()
