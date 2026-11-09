from __future__ import annotations

import logging
from pathlib import Path

from school_lab.errors import SubmissionError
from school_lab.hashing import submission_hash
from school_lab.models import Acceptance, ImportSummary
from school_lab.parsing import decode_json, parse_submission
from school_lab.repositories import SubmissionRepository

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


def import_jsonl_path(path: Path, service: SubmissionService) -> ImportSummary:
    """Import submissions line by line from a JSONL file, continuing after row errors."""
    summary = ImportSummary()
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            try:
                raw = decode_json(line)
                result = service.accept(raw)
            except SubmissionError as exc:
                summary.errors.append({"line_no": line_no, **exc.to_dict()})
            else:
                if result.status == "accepted":
                    summary.accepted.append(result.submission_id)
                else:
                    summary.duplicate.append(result.submission_id)
    return summary
