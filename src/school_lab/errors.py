from __future__ import annotations


class SubmissionError(Exception):
    """Structured domain error for JSON parsing, schema validation, and ID conflicts."""

    def __init__(self, code: str, field: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.field = field
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "field": self.field,
            "message": self.message,
        }


class AnalysisFailure(Exception):
    """Raised when an analyzer, registry lookup, or report boundary check fails."""


class QueueFullError(AnalysisFailure):
    """Raised when the bounded job queue reaches queue_limit."""


class PermanentError(AnalysisFailure):
    """Non-retryable error (invalid input, unsupported code, contract violation)."""


class TransientError(AnalysisFailure):
    """Retryable error (temporary unavailability, timeout, transient lock)."""


def is_transient_error(exc: Exception) -> bool:
    return isinstance(exc, (TransientError, TimeoutError))
