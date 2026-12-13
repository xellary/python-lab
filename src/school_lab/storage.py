from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Protocol

from school_lab.errors import AnalysisFailure, SubmissionError
from school_lab.models import (
    AIDeclaration,
    AnalysisJob,
    AnalysisReport,
    DecisionOutcome,
    Evidence,
    Finding,
    JobAttemptRecord,
    JobStatus,
    Submission,
    TeacherDecision,
)

VALID_DECISION_OUTCOMES: frozenset[str] = frozenset(
    {"no_issue", "needs_clarification", "policy_violation"}
)


def validate_teacher_decision(decision: TeacherDecision) -> None:
    if not isinstance(decision.teacher_id, str) or not decision.teacher_id.strip():
        raise SubmissionError("schema_error", "teacher_id", "Идентификатор преподавателя обязателен")
    if decision.outcome not in VALID_DECISION_OUTCOMES:
        raise SubmissionError(
            "schema_error",
            "outcome",
            f"Недопустимый outcome: {decision.outcome!r}",
        )
    if not isinstance(decision.rationale, str):
        raise SubmissionError("schema_error", "rationale", "Поле rationale должно быть строкой")
    if decision.outcome == "policy_violation" and not decision.rationale.strip():
        raise SubmissionError(
            "schema_error",
            "rationale",
            "При outcome='policy_violation' требуется непустое обоснование rationale",
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _serialize_findings(findings: tuple[Finding, ...]) -> str:
    return json.dumps([asdict(item) for item in findings], ensure_ascii=False)


def _deserialize_findings(payload: str) -> tuple[Finding, ...]:
    raw_list = json.loads(payload)
    result: list[Finding] = []
    for item in raw_list:
        evidence = tuple(
            Evidence(
                submission_id=ev["submission_id"],
                field=ev["field"],
                start_line=ev["start_line"],
                end_line=ev["end_line"],
            )
            for ev in item["evidence"]
        )
        result.append(
            Finding(
                kind=item["kind"],
                score=item["score"],
                evidence=evidence,
                explanation=item["explanation"],
            )
        )
    return tuple(result)


class LabStorage(Protocol):
    def get(self, submission_id: str) -> Submission | None: ...

    def add(self, submission: Submission) -> None: ...

    def list_submissions(self) -> list[Submission]: ...

    def create_job(self, job: AnalysisJob) -> AnalysisJob: ...

    def get_job(self, job_id: str) -> AnalysisJob | None: ...

    def list_jobs(self, submission_id: str | None = None) -> list[AnalysisJob]: ...

    def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        started_at: str | None = None,
        finished_at: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> AnalysisJob: ...

    def complete_job_with_report(
        self,
        job_id: str,
        report: AnalysisReport,
        finished_at: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> tuple[AnalysisJob, AnalysisReport]: ...

    def get_report(self, report_id: str) -> AnalysisReport | None: ...

    def get_report_by_job(self, job_id: str) -> AnalysisReport | None: ...

    def list_reports(self, submission_id: str | None = None) -> list[AnalysisReport]: ...

    def recover_incomplete_jobs(self) -> list[AnalysisJob]: ...

    def record_attempt(self, attempt: JobAttemptRecord) -> None: ...

    def list_attempts(self, job_id: str | None = None) -> list[JobAttemptRecord]: ...

    def find_succeeded_job(
        self,
        submission_id: str,
        analyzer_id: str,
        config_hash: str,
    ) -> AnalysisJob | None: ...

    def add_teacher_decision(self, decision: TeacherDecision) -> TeacherDecision: ...

    def list_teacher_decisions(self, report_id: str | None = None) -> list[TeacherDecision]: ...

    def close(self) -> None: ...


class InMemoryLabStorage:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._submissions: dict[str, Submission] = {}
        self._jobs: dict[str, AnalysisJob] = {}
        self._job_order: list[str] = []
        self._idempotency: dict[str, str] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._report_by_job: dict[str, str] = {}
        self._attempts: list[JobAttemptRecord] = []
        self._decisions: list[TeacherDecision] = []

    def __enter__(self) -> InMemoryLabStorage:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        return

    def get(self, submission_id: str) -> Submission | None:
        with self._lock:
            return self._submissions.get(submission_id)

    def add(self, submission: Submission) -> None:
        with self._lock:
            if submission.submission_id in self._submissions:
                raise SubmissionError(
                    "conflict",
                    "submission_id",
                    "Сдача с таким идентификатором уже сохранена",
                )
            self._submissions[submission.submission_id] = submission

    def list_submissions(self) -> list[Submission]:
        with self._lock:
            return list(self._submissions.values())

    def create_job(self, job: AnalysisJob) -> AnalysisJob:
        with self._lock:
            if job.submission_id not in self._submissions:
                raise AnalysisFailure(f"Сдача {job.submission_id!r} не найдена в хранилище")

            if job.idempotency_key is not None and job.idempotency_key in self._idempotency:
                existing = self._jobs[self._idempotency[job.idempotency_key]]
                if (
                    existing.submission_hash == job.submission_hash
                    and existing.analyzer_id == job.analyzer_id
                    and existing.config_hash == job.config_hash
                ):
                    return existing
                raise SubmissionError(
                    "conflict",
                    "idempotency_key",
                    f"Ключ идемпотентности {job.idempotency_key!r} уже использован с другой нагрузкой",
                )

            prior_attempts = [
                existing.attempt_no
                for existing in self._jobs.values()
                if existing.submission_id == job.submission_id
                and existing.analyzer_id == job.analyzer_id
                and existing.config_hash == job.config_hash
            ]
            next_attempt = max(prior_attempts, default=0) + 1
            stored = replace(job, attempt_no=max(job.attempt_no, next_attempt))
            self._jobs[stored.job_id] = stored
            self._job_order.append(stored.job_id)
            if stored.idempotency_key is not None:
                self._idempotency[stored.idempotency_key] = stored.job_id
            return stored

    def get_job(self, job_id: str) -> AnalysisJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, submission_id: str | None = None) -> list[AnalysisJob]:
        with self._lock:
            jobs = [self._jobs[jid] for jid in self._job_order]
            if submission_id is not None:
                return [j for j in jobs if j.submission_id == submission_id]
            return jobs

    def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        started_at: str | None = None,
        finished_at: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> AnalysisJob:
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                raise AnalysisFailure(f"Задание {job_id!r} не найдено")
            updated = replace(
                current,
                status=status,
                started_at=current.started_at if started_at is None else started_at,
                finished_at=current.finished_at if finished_at is None else finished_at,
                error_code=error_code,
                error_message=error_message,
            )
            self._jobs[job_id] = updated
            return updated

    def complete_job_with_report(
        self,
        job_id: str,
        report: AnalysisReport,
        finished_at: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> tuple[AnalysisJob, AnalysisReport]:
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                raise AnalysisFailure(f"Задание {job_id!r} не найдено")
            existing_rid = self._report_by_job.get(job_id)
            if existing_rid is not None and current.status == "succeeded":
                return current, self._reports[existing_rid]
            if report.report_id in self._reports:
                raise AnalysisFailure(f"Отчёт {report.report_id!r} уже сохранён")

            jobs_snapshot = dict(self._jobs)
            reports_snapshot = dict(self._reports)
            by_job_snapshot = dict(self._report_by_job)
            try:
                updated_job = replace(
                    current,
                    status="succeeded",
                    finished_at=finished_at,
                    report_id=report.report_id,
                    error_code=None,
                    error_message=None,
                )
                self._reports[report.report_id] = report
                self._report_by_job[job_id] = report.report_id
                self._jobs[job_id] = updated_job
                if before_commit is not None:
                    before_commit()
                return updated_job, report
            except Exception:
                self._jobs = jobs_snapshot
                self._reports = reports_snapshot
                self._report_by_job = by_job_snapshot
                raise

    def get_report(self, report_id: str) -> AnalysisReport | None:
        with self._lock:
            return self._reports.get(report_id)

    def get_report_by_job(self, job_id: str) -> AnalysisReport | None:
        with self._lock:
            rid = self._report_by_job.get(job_id)
            return self._reports.get(rid) if rid is not None else None

    def list_reports(self, submission_id: str | None = None) -> list[AnalysisReport]:
        with self._lock:
            reports = list(self._reports.values())
            if submission_id is not None:
                return [r for r in reports if r.submission_id == submission_id]
            return reports

    def recover_incomplete_jobs(self) -> list[AnalysisJob]:
        with self._lock:
            recovered: list[AnalysisJob] = []
            now = _utc_now_iso()
            for jid in self._job_order:
                job = self._jobs[jid]
                if job.status in {"queued", "running"}:
                    updated = replace(
                        job,
                        status="failed",
                        finished_at=now,
                        error_code="interrupted_on_restart",
                        error_message="Выполнение прервано из-за перезапуска процесса",
                    )
                    self._jobs[jid] = updated
                    recovered.append(updated)
            return recovered

    def record_attempt(self, attempt: JobAttemptRecord) -> None:
        with self._lock:
            self._attempts.append(attempt)

    def list_attempts(self, job_id: str | None = None) -> list[JobAttemptRecord]:
        with self._lock:
            if job_id is not None:
                return [a for a in self._attempts if a.job_id == job_id]
            return list(self._attempts)

    def find_succeeded_job(
        self,
        submission_id: str,
        analyzer_id: str,
        config_hash: str,
    ) -> AnalysisJob | None:
        with self._lock:
            for jid in self._job_order:
                job = self._jobs[jid]
                if (
                    job.submission_id == submission_id
                    and job.analyzer_id == analyzer_id
                    and job.config_hash == config_hash
                    and job.status == "succeeded"
                ):
                    return job
            return None

    def add_teacher_decision(self, decision: TeacherDecision) -> TeacherDecision:
        validate_teacher_decision(decision)
        with self._lock:
            if decision.report_id not in self._reports:
                raise AnalysisFailure(f"Отчёт {decision.report_id!r} не найден")
            self._decisions.append(decision)
            return decision

    def list_teacher_decisions(self, report_id: str | None = None) -> list[TeacherDecision]:
        with self._lock:
            if report_id is not None:
                return [d for d in self._decisions if d.report_id == report_id]
            return list(self._decisions)


class SQLiteLabStorage:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._init_schema()

    def __enter__(self) -> SQLiteLabStorage:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS submissions (
                    submission_id TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL,
                    student_id TEXT NOT NULL,
                    assignment_id TEXT NOT NULL,
                    submitted_at TEXT NOT NULL,
                    text TEXT NOT NULL,
                    code TEXT NOT NULL,
                    template_id TEXT,
                    ai_used INTEGER NOT NULL,
                    ai_tool TEXT,
                    ai_purpose TEXT,
                    ai_verified INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT UNIQUE NOT NULL,
                    submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
                    submission_hash TEXT NOT NULL,
                    analyzer_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    idempotency_key TEXT UNIQUE,
                    report_id TEXT,
                    error_code TEXT,
                    error_message TEXT
                );

                CREATE TABLE IF NOT EXISTS reports (
                    report_id TEXT PRIMARY KEY,
                    job_id TEXT UNIQUE NOT NULL REFERENCES jobs(job_id),
                    submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
                    submission_hash TEXT NOT NULL,
                    analyzer_id TEXT NOT NULL,
                    analyzer_version TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    findings_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    review_required INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS job_attempts (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    attempt_no INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    duration_ms REAL NOT NULL,
                    error_code TEXT,
                    error_message TEXT,
                    analyzer_version TEXT NOT NULL,
                    correlation_id TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS teacher_decisions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    decision_id TEXT UNIQUE NOT NULL,
                    report_id TEXT NOT NULL REFERENCES reports(report_id),
                    teacher_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_submission(row: sqlite3.Row) -> Submission:
        return Submission(
            schema_version=int(row["schema_version"]),
            submission_id=str(row["submission_id"]),
            student_id=str(row["student_id"]),
            assignment_id=str(row["assignment_id"]),
            submitted_at=str(row["submitted_at"]),
            text=str(row["text"]),
            code=str(row["code"]),
            template_id=row["template_id"],
            ai_declaration=AIDeclaration(
                used=bool(row["ai_used"]),
                tool=row["ai_tool"],
                purpose=row["ai_purpose"],
                verified_by_student=bool(row["ai_verified"]),
            ),
        )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> AnalysisJob:
        return AnalysisJob(
            job_id=str(row["job_id"]),
            submission_id=str(row["submission_id"]),
            submission_hash=str(row["submission_hash"]),
            analyzer_id=str(row["analyzer_id"]),
            config_hash=str(row["config_hash"]),
            status=row["status"],
            attempt_no=int(row["attempt_no"]),
            created_at=str(row["created_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            idempotency_key=row["idempotency_key"],
            report_id=row["report_id"],
            error_code=row["error_code"],
            error_message=row["error_message"],
        )

    @staticmethod
    def _row_to_report(row: sqlite3.Row) -> AnalysisReport:
        return AnalysisReport(
            report_id=str(row["report_id"]),
            submission_id=str(row["submission_id"]),
            submission_hash=str(row["submission_hash"]),
            analyzer_id=str(row["analyzer_id"]),
            analyzer_version=str(row["analyzer_version"]),
            config_hash=str(row["config_hash"]),
            findings=_deserialize_findings(str(row["findings_json"])),
            created_at=str(row["created_at"]),
            review_required=bool(row["review_required"]),
        )

    def get(self, submission_id: str) -> Submission | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM submissions WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()
            return self._row_to_submission(row) if row is not None else None

    def add(self, submission: Submission) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO submissions (
                        submission_id, schema_version, student_id, assignment_id,
                        submitted_at, text, code, template_id,
                        ai_used, ai_tool, ai_purpose, ai_verified
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        submission.submission_id,
                        submission.schema_version,
                        submission.student_id,
                        submission.assignment_id,
                        submission.submitted_at,
                        submission.text,
                        submission.code,
                        submission.template_id,
                        int(submission.ai_declaration.used),
                        submission.ai_declaration.tool,
                        submission.ai_declaration.purpose,
                        int(submission.ai_declaration.verified_by_student),
                    ),
                )
                self._conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                self._conn.execute("ROLLBACK")
                raise SubmissionError(
                    "conflict",
                    "submission_id",
                    "Сдача с таким идентификатором уже сохранена",
                ) from exc
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_submissions(self) -> list[Submission]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM submissions ORDER BY submission_id"
            ).fetchall()
            return [self._row_to_submission(row) for row in rows]

    def create_job(self, job: AnalysisJob) -> AnalysisJob:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                sub_row = self._conn.execute(
                    "SELECT 1 FROM submissions WHERE submission_id = ?",
                    (job.submission_id,),
                ).fetchone()
                if sub_row is None:
                    self._conn.execute("ROLLBACK")
                    raise AnalysisFailure(f"Сдача {job.submission_id!r} не найдена в хранилище")

                if job.idempotency_key is not None:
                    existing_row = self._conn.execute(
                        "SELECT * FROM jobs WHERE idempotency_key = ?",
                        (job.idempotency_key,),
                    ).fetchone()
                    if existing_row is not None:
                        existing = self._row_to_job(existing_row)
                        self._conn.execute("COMMIT")
                        if (
                            existing.submission_hash == job.submission_hash
                            and existing.analyzer_id == job.analyzer_id
                            and existing.config_hash == job.config_hash
                        ):
                            return existing
                        raise SubmissionError(
                            "conflict",
                            "idempotency_key",
                            f"Ключ идемпотентности {job.idempotency_key!r} уже использован с другой нагрузкой",
                        )

                max_row = self._conn.execute(
                    """
                    SELECT COALESCE(MAX(attempt_no), 0) AS max_attempt
                    FROM jobs
                    WHERE submission_id = ? AND analyzer_id = ? AND config_hash = ?
                    """,
                    (job.submission_id, job.analyzer_id, job.config_hash),
                ).fetchone()
                next_attempt = int(max_row["max_attempt"]) + 1
                stored = replace(job, attempt_no=max(job.attempt_no, next_attempt))

                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, submission_id, submission_hash, analyzer_id, config_hash,
                        status, attempt_no, created_at, started_at, finished_at,
                        idempotency_key, report_id, error_code, error_message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stored.job_id,
                        stored.submission_id,
                        stored.submission_hash,
                        stored.analyzer_id,
                        stored.config_hash,
                        stored.status,
                        stored.attempt_no,
                        stored.created_at,
                        stored.started_at,
                        stored.finished_at,
                        stored.idempotency_key,
                        stored.report_id,
                        stored.error_code,
                        stored.error_message,
                    ),
                )
                self._conn.execute("COMMIT")
                return stored
            except (SubmissionError, AnalysisFailure):
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get_job(self, job_id: str) -> AnalysisJob | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return self._row_to_job(row) if row is not None else None

    def list_jobs(self, submission_id: str | None = None) -> list[AnalysisJob]:
        with self._lock:
            if submission_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE submission_id = ? ORDER BY seq ASC",
                    (submission_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM jobs ORDER BY seq ASC"
                ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        started_at: str | None = None,
        finished_at: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> AnalysisJob:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    raise AnalysisFailure(f"Задание {job_id!r} не найдено")
                current = self._row_to_job(row)

                existing_rep_row = self._conn.execute(
                    "SELECT * FROM reports WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if existing_rep_row is not None and current.status == "succeeded":
                    self._conn.execute("COMMIT")
                    return current, self._row_to_report(existing_rep_row)
                new_started = current.started_at if started_at is None else started_at
                new_finished = current.finished_at if finished_at is None else finished_at
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, started_at = ?, finished_at = ?,
                        error_code = ?, error_message = ?
                    WHERE job_id = ?
                    """,
                    (status, new_started, new_finished, error_code, error_message, job_id),
                )
                self._conn.execute("COMMIT")
                return replace(
                    current,
                    status=status,
                    started_at=new_started,
                    finished_at=new_finished,
                    error_code=error_code,
                    error_message=error_message,
                )
            except AnalysisFailure:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def complete_job_with_report(
        self,
        job_id: str,
        report: AnalysisReport,
        finished_at: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> tuple[AnalysisJob, AnalysisReport]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    raise AnalysisFailure(f"Задание {job_id!r} не найдено")
                current = self._row_to_job(row)

                existing_rep_row = self._conn.execute(
                    "SELECT * FROM reports WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if existing_rep_row is not None and current.status == "succeeded":
                    self._conn.execute("COMMIT")
                    return current, self._row_to_report(existing_rep_row)

                self._conn.execute(
                    """
                    INSERT INTO reports (
                        report_id, job_id, submission_id, submission_hash,
                        analyzer_id, analyzer_version, config_hash,
                        findings_json, created_at, review_required
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report.report_id,
                        job_id,
                        report.submission_id,
                        report.submission_hash,
                        report.analyzer_id,
                        report.analyzer_version,
                        report.config_hash,
                        _serialize_findings(report.findings),
                        report.created_at,
                        int(report.review_required),
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'succeeded', finished_at = ?, report_id = ?,
                        error_code = NULL, error_message = NULL
                    WHERE job_id = ?
                    """,
                    (finished_at, report.report_id, job_id),
                )
                if before_commit is not None:
                    before_commit()
                self._conn.execute("COMMIT")
                updated = replace(
                    current,
                    status="succeeded",
                    finished_at=finished_at,
                    report_id=report.report_id,
                    error_code=None,
                    error_message=None,
                )
                return updated, report
            except sqlite3.IntegrityError as exc:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise AnalysisFailure(f"Ошибка целостности при сохранении отчёта: {exc}") from exc
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get_report(self, report_id: str) -> AnalysisReport | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reports WHERE report_id = ?",
                (report_id,),
            ).fetchone()
            return self._row_to_report(row) if row is not None else None

    def get_report_by_job(self, job_id: str) -> AnalysisReport | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reports WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return self._row_to_report(row) if row is not None else None

    def list_reports(self, submission_id: str | None = None) -> list[AnalysisReport]:
        with self._lock:
            if submission_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM reports WHERE submission_id = ? ORDER BY created_at ASC",
                    (submission_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM reports ORDER BY created_at ASC"
                ).fetchall()
            return [self._row_to_report(row) for row in rows]

    def recover_incomplete_jobs(self) -> list[AnalysisJob]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY seq ASC"
                ).fetchall()
                now = _utc_now_iso()
                recovered: list[AnalysisJob] = []
                for row in rows:
                    job = self._row_to_job(row)
                    self._conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'failed', finished_at = ?,
                            error_code = 'interrupted_on_restart',
                            error_message = 'Выполнение прервано из-за перезапуска процесса'
                        WHERE job_id = ?
                        """,
                        (now, job.job_id),
                    )
                    recovered.append(
                        replace(
                            job,
                            status="failed",
                            finished_at=now,
                            error_code="interrupted_on_restart",
                            error_message="Выполнение прервано из-за перезапуска процесса",
                        )
                    )
                self._conn.execute("COMMIT")
                return recovered
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def record_attempt(self, attempt: JobAttemptRecord) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO job_attempts (
                        job_id, attempt_no, status, duration_ms,
                        error_code, error_message, analyzer_version,
                        correlation_id, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt.job_id,
                        attempt.attempt_no,
                        attempt.status,
                        attempt.duration_ms,
                        attempt.error_code,
                        attempt.error_message,
                        attempt.analyzer_version,
                        attempt.correlation_id,
                        attempt.recorded_at,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_attempts(self, job_id: str | None = None) -> list[JobAttemptRecord]:
        with self._lock:
            if job_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM job_attempts WHERE job_id = ? ORDER BY seq ASC",
                    (job_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM job_attempts ORDER BY seq ASC"
                ).fetchall()
            return [
                JobAttemptRecord(
                    job_id=str(row["job_id"]),
                    attempt_no=int(row["attempt_no"]),
                    status=str(row["status"]),
                    duration_ms=float(row["duration_ms"]),
                    error_code=row["error_code"],
                    error_message=row["error_message"],
                    analyzer_version=str(row["analyzer_version"]),
                    correlation_id=str(row["correlation_id"]),
                    recorded_at=str(row["recorded_at"]),
                )
                for row in rows
            ]

    def find_succeeded_job(
        self,
        submission_id: str,
        analyzer_id: str,
        config_hash: str,
    ) -> AnalysisJob | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE submission_id = ? AND analyzer_id = ? AND config_hash = ?
                  AND status = 'succeeded'
                ORDER BY seq ASC
                LIMIT 1
                """,
                (submission_id, analyzer_id, config_hash),
            ).fetchone()
            return self._row_to_job(row) if row is not None else None

    def add_teacher_decision(self, decision: TeacherDecision) -> TeacherDecision:
        validate_teacher_decision(decision)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rep_row = self._conn.execute(
                    "SELECT 1 FROM reports WHERE report_id = ?",
                    (decision.report_id,),
                ).fetchone()
                if rep_row is None:
                    self._conn.execute("ROLLBACK")
                    raise AnalysisFailure(f"Отчёт {decision.report_id!r} не найден")
                self._conn.execute(
                    """
                    INSERT INTO teacher_decisions (
                        decision_id, report_id, teacher_id, outcome, rationale, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        decision.decision_id,
                        decision.report_id,
                        decision.teacher_id,
                        decision.outcome,
                        decision.rationale,
                        decision.created_at,
                    ),
                )
                self._conn.execute("COMMIT")
                return decision
            except (AnalysisFailure, SubmissionError):
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_teacher_decisions(self, report_id: str | None = None) -> list[TeacherDecision]:
        with self._lock:
            if report_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM teacher_decisions WHERE report_id = ? ORDER BY seq ASC",
                    (report_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM teacher_decisions ORDER BY seq ASC"
                ).fetchall()
            return [
                TeacherDecision(
                    decision_id=str(row["decision_id"]),
                    report_id=str(row["report_id"]),
                    teacher_id=str(row["teacher_id"]),
                    outcome=row["outcome"],
                    rationale=str(row["rationale"]),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            ]

    def backup_to(self, destination: Path | str) -> Path:
        dst_path = Path(destination)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with sqlite3.connect(str(dst_path)) as dst_conn:
                self._conn.backup(dst_conn)
        return dst_path


def restore_sqlite_backup(backup_path: Path | str, target_db: Path | str) -> Path:
    src = Path(backup_path)
    dst = Path(target_db)
    if not src.exists():
        raise FileNotFoundError(f"Файл резервной копии не найден: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(src)) as src_conn, sqlite3.connect(str(dst)) as dst_conn:
        src_conn.backup(dst_conn)
    return dst
