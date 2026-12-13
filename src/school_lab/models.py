from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol

from school_lab.errors import SubmissionError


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


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """Single record yielded by a SubmissionSource with its 1-based line number."""

    line_no: int
    raw: object = None
    error: SubmissionError | None = None


@dataclass(slots=True)
class ImportSummary:
    """Aggregated outcome of importing a sequence of submission records."""

    accepted: list[str] = field(default_factory=list)
    duplicate: list[str] = field(default_factory=list)
    errors: list[dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Evidence:
    """Inclusive 1-based line range referencing original submission text or code."""

    submission_id: str
    field: Literal["text", "code"]
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class Finding:
    """Single machine observation produced by an analyzer."""

    kind: Literal["similarity", "rubric_feedback", "processing_error"]
    score: float | None
    evidence: tuple[Evidence, ...]
    explanation: str


@dataclass(frozen=True, slots=True)
class AnalysisReport:
    """Immutable report binding analyzer observations to a specific submission and config."""

    report_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    analyzer_version: str
    config_hash: str
    findings: tuple[Finding, ...]
    created_at: str
    review_required: bool


class SubmissionLookup(Protocol):
    """Read-only interface providing analyzers access to stored submissions when needed."""

    def get(self, submission_id: str) -> Submission | None: ...


JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "timed_out"]


@dataclass(frozen=True, slots=True)
class AnalysisJob:
    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    status: JobStatus
    attempt_no: int
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    idempotency_key: str | None = None
    report_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class JobAttemptRecord:
    job_id: str
    attempt_no: int
    status: str
    duration_ms: float
    error_code: str | None
    error_message: str | None
    analyzer_version: str
    correlation_id: str
    recorded_at: str


DecisionOutcome = Literal["no_issue", "needs_clarification", "policy_violation"]


@dataclass(frozen=True, slots=True)
class TeacherDecision:
    decision_id: str
    report_id: str
    teacher_id: str
    outcome: DecisionOutcome
    rationale: str
    created_at: str


@dataclass(frozen=True, slots=True)
class AnalysisContext:
    """Immutable execution context passed to analyzers."""

    assignment: Assignment
    config_version: str = "1"
    submissions: SubmissionLookup | None = field(default=None, compare=False, repr=False)

    def config_payload(self) -> dict[str, object]:
        """Return canonical configuration data hashed into AnalysisReport.config_hash."""
        return {
            "assignment": asdict(self.assignment),
            "config_version": self.config_version,
        }
