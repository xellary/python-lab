from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal


@dataclass(frozen=True, slots=True)
class AIDeclaration:
    """Student declaration of AI tool usage for a specific submission."""

    used: bool
    tool: str | None
    purpose: str | None
    verified_by_student: bool


@dataclass(frozen=True, slots=True)
class Submission:
    """Immutable version of a student's laboratory submission."""

    schema_version: int
    submission_id: str
    student_id: str
    assignment_id: str
    submitted_at: str
    text: str
    code: str
    template_id: str | None
    ai_declaration: AIDeclaration


@dataclass(frozen=True, slots=True)
class Assignment:
    """Assignment specification including the allowed starter template and requirements."""

    assignment_id: str
    allowed_template: str
    requirements: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Acceptance:
    """Outcome of accepting a valid submission into the repository."""

    status: Literal["accepted", "duplicate"]
    submission_id: str
    content_hash: str


@dataclass(slots=True)
class ImportSummary:
    """Aggregated outcome of importing a sequence of submission records."""

    accepted: list[str] = field(default_factory=list)
    duplicate: list[str] = field(default_factory=list)
    errors: list[dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)
