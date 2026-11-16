from __future__ import annotations

import logging

from school_lab.analyzers import AnalyzerRegistry, validate_report
from school_lab.errors import AnalysisFailure, SubmissionError
from school_lab.hashing import submission_hash
from school_lab.models import (
    Acceptance,
    AnalysisContext,
    AnalysisReport,
    ImportSummary,
)
from school_lab.parsing import parse_submission
from school_lab.repositories import SubmissionRepository
from school_lab.sources import SubmissionSource

logger = logging.getLogger(__name__)


class SubmissionService:
    """Domain service coordinating validation, deduplication, conflict checks, and storage."""

    def __init__(self, repository: SubmissionRepository) -> None:
        self.repository = repository

    def accept(self, raw: object) -> Acceptance:
        submission = parse_submission(raw)
        digest = submission_hash(submission)
        previous = self.repository.get(submission.submission_id)
        if previous is not None:
            if submission_hash(previous) != digest:
                logger.info(
                    "submission_id=%s status=conflict",
                    submission.submission_id,
                )
                raise SubmissionError(
                    "conflict",
                    "submission_id",
                    "Сдача с тем же submission_id уже существует с другим содержимым; "
                    "для новой версии требуется новый submission_id",
                )
            logger.info(
                "submission_id=%s status=duplicate",
                submission.submission_id,
            )
            return Acceptance("duplicate", submission.submission_id, digest)

        self.repository.add(submission)
        logger.info(
            "submission_id=%s status=accepted",
            submission.submission_id,
        )
        return Acceptance("accepted", submission.submission_id, digest)


def import_source(source: SubmissionSource, service: SubmissionService) -> ImportSummary:
    """Import records from any SubmissionSource, recording per-line errors without halting."""
    summary = ImportSummary()
    with source.open() as records:
        for record in records:
            if record.error is not None:
                summary.errors.append(
                    {"line_no": record.line_no, **record.error.to_dict()}
                )
                continue
            try:
                result = service.accept(record.raw)
            except SubmissionError as exc:
                summary.errors.append({"line_no": record.line_no, **exc.to_dict()})
            else:
                if result.status == "accepted":
                    summary.accepted.append(result.submission_id)
                else:
                    summary.duplicate.append(result.submission_id)
    return summary


class AnalysisService:
    """Central analysis orchestrator selecting analyzers purely via AnalyzerRegistry."""

    def __init__(
        self,
        repository: SubmissionRepository,
        registry: AnalyzerRegistry,
    ) -> None:
        self.repository = repository
        self.registry = registry

    def run(
        self,
        submission_id: str,
        analyzer_name: str,
        context: AnalysisContext,
    ) -> AnalysisReport:
        submission = self.repository.get(submission_id)
        if submission is None:
            raise AnalysisFailure(
                f"Сдача {submission_id!r} не найдена; анализ возможен только после приёма"
            )
        if submission.assignment_id != context.assignment.assignment_id:
            raise AnalysisFailure(
                f"Контекст задания {context.assignment.assignment_id!r} "
                f"не соответствует заданию сдачи {submission.assignment_id!r}"
            )

        analyzer = self.registry.create(analyzer_name)
        try:
            report = analyzer.analyze(submission, context)
        except AnalysisFailure:
            logger.warning(
                "submission_id=%s analyzer_id=%s status=analysis_failure",
                submission.submission_id,
                analyzer.analyzer_id,
            )
            raise
        except Exception as exc:
            logger.exception(
                "submission_id=%s analyzer_id=%s status=unexpected_analyzer_error",
                submission.submission_id,
                analyzer.analyzer_id,
            )
            raise AnalysisFailure(
                f"Ошибка выполнения анализатора {analyzer.analyzer_id!r}: {exc}"
            ) from exc

        validate_report(report, submission, context)
        if (
            report.analyzer_id != analyzer.analyzer_id
            or report.analyzer_version != analyzer.analyzer_version
        ):
            raise AnalysisFailure("Метаданные отчёта не соответствуют вызванному анализатору")

        logger.info(
            "submission_id=%s analyzer_id=%s analyzer_version=%s status=success",
            submission.submission_id,
            report.analyzer_id,
            report.analyzer_version,
        )
        return report
