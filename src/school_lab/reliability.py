from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import random
import re
import sys
import time
from typing import TextIO
from uuid import uuid4

from school_lab.analyzers import AnalyzerRegistry, validate_report
from school_lab.errors import (
    AnalysisFailure,
    PermanentError,
    is_transient_error,
)
from school_lab.hashing import config_hash, submission_hash
from school_lab.models import (
    AnalysisContext,
    AnalysisJob,
    AnalysisReport,
    DecisionOutcome,
    JobAttemptRecord,
    TeacherDecision,
)
from school_lab.storage import LabStorage

_SECRET_PATTERN = re.compile(
    r"(?i)(?:bearer\s+[A-Za-z0-9._\-]+|(?:token|password|secret|api_key)\s*[=:]\s*[^\s,;\"']+|sk-[A-Za-z0-9_\-]{8,})"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_sensitive(text: str) -> str:
    return _SECRET_PATTERN.sub("[REDACTED]", text)


class SimulatedCrashError(RuntimeError):
    """Raised by test hooks to simulate process crash at a specific boundary."""


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_backoff_sec: float = 0.05
    max_backoff_sec: float = 1.0
    jitter_ratio: float = 0.2
    rng: Callable[[], float] = random.random
    sleep_fn: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_backoff_sec < 0 or self.max_backoff_sec < 0:
            raise ValueError("backoff must be >= 0")
        if not 0.0 <= self.jitter_ratio <= 1.0:
            raise ValueError("jitter_ratio must be in [0, 1]")

    def compute_delay(self, attempt_no: int) -> float:
        exp_delay = min(self.max_backoff_sec, self.base_backoff_sec * (2 ** max(0, attempt_no - 1)))
        if self.jitter_ratio == 0.0 or exp_delay == 0.0:
            return exp_delay
        jitter = exp_delay * self.jitter_ratio * self.rng()
        return exp_delay + jitter


class StructuredEventLogger:
    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream
        self.events: list[dict[str, object]] = []

    def emit(
        self,
        *,
        correlation_id: str,
        job_id: str,
        attempt_no: int,
        status: str,
        duration_ms: float,
        error_code: str | None,
        analyzer_version: str,
    ) -> dict[str, object]:
        event: dict[str, object] = {
            "timestamp": _utc_now_iso(),
            "correlation_id": correlation_id,
            "job_id": job_id,
            "attempt_no": attempt_no,
            "status": status,
            "duration_ms": round(duration_ms, 3),
            "error_code": None if error_code is None else redact_sensitive(error_code),
            "analyzer_version": analyzer_version,
        }
        self.events.append(event)
        if self._stream is not None:
            self._stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._stream.flush()
        return event


@dataclass(frozen=True, slots=True)
class PipelineRunResult:
    correlation_id: str
    recovered_jobs: tuple[str, ...]
    processed_jobs: tuple[str, ...]
    skipped_completed: tuple[str, ...]
    failed_jobs: tuple[str, ...]
    total_retries: int
    delays_sec: tuple[float, ...]
    diagnostics: dict[str, object]


class ReliablePipelineRunner:
    def __init__(
        self,
        storage: LabStorage,
        registry: AnalyzerRegistry,
        *,
        retry_policy: RetryPolicy | None = None,
        event_logger: StructuredEventLogger | None = None,
    ) -> None:
        self.storage = storage
        self.registry = registry
        self.retry_policy = RetryPolicy() if retry_policy is None else retry_policy
        self.event_logger = StructuredEventLogger() if event_logger is None else event_logger

    def run(
        self,
        items: Sequence[tuple[str, str, AnalysisContext]],
        *,
        correlation_id: str | None = None,
        crash_after_compute: Callable[[str], bool] | None = None,
        crash_after_save_before_ack: Callable[[str], bool] | None = None,
    ) -> PipelineRunResult:
        corr_id = str(uuid4()) if correlation_id is None else correlation_id
        recovered = self.storage.recover_incomplete_jobs()
        recovered_ids = tuple(j.job_id for j in recovered)

        processed: list[str] = []
        skipped: list[str] = []
        failed: list[str] = []
        delays: list[float] = []
        total_retries = 0

        for submission_id, analyzer_name, context in items:
            submission = self.storage.get(submission_id)
            if submission is None:
                continue
            cfg_h = config_hash(context)
            sub_h = submission_hash(submission)

            already_done = self.storage.find_succeeded_job(submission_id, analyzer_name, cfg_h)
            if already_done is not None:
                skipped.append(already_done.job_id)
                self.event_logger.emit(
                    correlation_id=corr_id,
                    job_id=already_done.job_id,
                    attempt_no=already_done.attempt_no,
                    status="skipped_completed",
                    duration_ms=0.0,
                    error_code=None,
                    analyzer_version="cached",
                )
                continue

            job = self.storage.create_job(
                AnalysisJob(
                    job_id=str(uuid4()),
                    submission_id=submission_id,
                    submission_hash=sub_h,
                    analyzer_id=analyzer_name,
                    config_hash=cfg_h,
                    status="queued",
                    attempt_no=1,
                    created_at=_utc_now_iso(),
                )
            )
            self.storage.update_job_status(job.job_id, "running", started_at=_utc_now_iso())

            analyzer_version = "unknown"
            succeeded = False

            for attempt in range(1, self.retry_policy.max_attempts + 1):
                t0 = time.perf_counter()
                try:
                    analyzer = self.registry.create(analyzer_name)
                    analyzer_version = analyzer.analyzer_version
                    report = analyzer.analyze(submission, context)
                    validate_report(report, submission, context)
                    if (
                        report.analyzer_id != analyzer.analyzer_id
                        or report.analyzer_version != analyzer.analyzer_version
                    ):
                        raise PermanentError("Метаданные отчёта не соответствуют анализатору")

                    if crash_after_compute is not None and crash_after_compute(submission_id):
                        raise SimulatedCrashError("Simulated crash after computation before save")

                    self.storage.complete_job_with_report(job.job_id, report, _utc_now_iso())

                    duration_ms = (time.perf_counter() - t0) * 1000.0
                    self.storage.record_attempt(
                        JobAttemptRecord(
                            job_id=job.job_id,
                            attempt_no=attempt,
                            status="succeeded",
                            duration_ms=duration_ms,
                            error_code=None,
                            error_message=None,
                            analyzer_version=analyzer_version,
                            correlation_id=corr_id,
                            recorded_at=_utc_now_iso(),
                        )
                    )
                    self.event_logger.emit(
                        correlation_id=corr_id,
                        job_id=job.job_id,
                        attempt_no=attempt,
                        status="succeeded",
                        duration_ms=duration_ms,
                        error_code=None,
                        analyzer_version=analyzer_version,
                    )

                    if crash_after_save_before_ack is not None and crash_after_save_before_ack(submission_id):
                        raise SimulatedCrashError("Simulated crash after save before acknowledgement")

                    processed.append(job.job_id)
                    succeeded = True
                    break
                except SimulatedCrashError:
                    raise
                except Exception as exc:
                    duration_ms = (time.perf_counter() - t0) * 1000.0
                    transient = is_transient_error(exc)
                    err_code = "transient_error" if transient else "permanent_error"
                    safe_msg = redact_sensitive(str(exc))

                    self.storage.record_attempt(
                        JobAttemptRecord(
                            job_id=job.job_id,
                            attempt_no=attempt,
                            status="retrying" if (transient and attempt < self.retry_policy.max_attempts) else "failed",
                            duration_ms=duration_ms,
                            error_code=err_code,
                            error_message=safe_msg,
                            analyzer_version=analyzer_version,
                            correlation_id=corr_id,
                            recorded_at=_utc_now_iso(),
                        )
                    )
                    self.event_logger.emit(
                        correlation_id=corr_id,
                        job_id=job.job_id,
                        attempt_no=attempt,
                        status="retrying" if (transient and attempt < self.retry_policy.max_attempts) else "failed",
                        duration_ms=duration_ms,
                        error_code=err_code,
                        analyzer_version=analyzer_version,
                    )

                    if transient and attempt < self.retry_policy.max_attempts:
                        total_retries += 1
                        delay = self.retry_policy.compute_delay(attempt)
                        delays.append(delay)
                        self.retry_policy.sleep_fn(delay)
                        continue

                    self.storage.update_job_status(
                        job.job_id,
                        "failed",
                        finished_at=_utc_now_iso(),
                        error_code=err_code,
                        error_message=safe_msg,
                    )
                    failed.append(job.job_id)
                    break

            if not succeeded and job.job_id not in failed:
                failed.append(job.job_id)

        return PipelineRunResult(
            correlation_id=corr_id,
            recovered_jobs=recovered_ids,
            processed_jobs=tuple(processed),
            skipped_completed=tuple(skipped),
            failed_jobs=tuple(failed),
            total_retries=total_retries,
            delays_sec=tuple(delays),
            diagnostics=build_diagnostic_report(self.storage),
        )


def build_diagnostic_report(storage: LabStorage) -> dict[str, object]:
    jobs = storage.list_jobs()
    attempts = storage.list_attempts()
    status_counts = dict(Counter(j.status for j in jobs))
    total_duration_ms = round(sum(a.duration_ms for a in attempts), 3)
    retries_count = sum(1 for a in attempts if a.attempt_no > 1)
    failed_summary = [
        {
            "job_id": j.job_id,
            "submission_id": j.submission_id,
            "analyzer_id": j.analyzer_id,
            "error_code": j.error_code,
            "error_message": None if j.error_message is None else redact_sensitive(j.error_message),
        }
        for j in jobs
        if j.status in {"failed", "timed_out"}
    ]
    return {
        "total_jobs": len(jobs),
        "counts_by_status": status_counts,
        "total_attempts": len(attempts),
        "total_retries": retries_count,
        "total_duration_ms": total_duration_ms,
        "failed_jobs": failed_summary,
    }


def record_teacher_decision(
    storage: LabStorage,
    *,
    report_id: str,
    teacher_id: str,
    outcome: DecisionOutcome,
    rationale: str,
) -> TeacherDecision:
    decision = TeacherDecision(
        decision_id=str(uuid4()),
        report_id=report_id,
        teacher_id=teacher_id,
        outcome=outcome,
        rationale=rationale,
        created_at=_utc_now_iso(),
    )
    return storage.add_teacher_decision(decision)


def build_student_feedback(
    storage: LabStorage,
    submission_id: str,
) -> dict[str, object]:
    submission = storage.get(submission_id)
    if submission is None:
        raise AnalysisFailure(f"Сдача {submission_id!r} не найдена")
    reports = storage.list_reports(submission_id=submission_id)
    items: list[dict[str, object]] = []
    for rep in reports:
        decisions = storage.list_teacher_decisions(report_id=rep.report_id)
        items.append(
            {
                "report": asdict(rep),
                "teacher_decisions": [asdict(d) for d in decisions],
            }
        )
    return {
        "submission_id": submission.submission_id,
        "student_id": submission.student_id,
        "assignment_id": submission.assignment_id,
        "ai_declaration": asdict(submission.ai_declaration),
        "reviews": items,
    }
