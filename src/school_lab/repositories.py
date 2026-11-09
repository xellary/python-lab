from __future__ import annotations

from typing import Protocol

from school_lab.errors import SubmissionError
from school_lab.models import Submission


class SubmissionRepository(Protocol):
    """Structural contract for storing and retrieving validated submissions."""

    def get(self, submission_id: str) -> Submission | None: ...

    def add(self, submission: Submission) -> None: ...


class InMemorySubmissionRepository:
    """In-memory repository storing immutable submissions by submission_id."""

    def __init__(self) -> None:
        self._items: dict[str, Submission] = {}

    def get(self, submission_id: str) -> Submission | None:
        return self._items.get(submission_id)

    def add(self, submission: Submission) -> None:
        if submission.submission_id in self._items:
            raise SubmissionError(
                "conflict",
                "submission_id",
                "Сдача с таким идентификатором уже сохранена",
            )
        self._items[submission.submission_id] = submission

    def __len__(self) -> int:
        return len(self._items)
