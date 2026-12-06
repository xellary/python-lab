from __future__ import annotations

import asyncio
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import threading
import time
from typing import Protocol
from uuid import uuid4

from school_lab.analyzers import Analyzer, AnalyzerRegistry, make_report, validate_report
from school_lab.errors import AnalysisFailure, QueueFullError
from school_lab.features import extract_ast_features, extract_token_features
from school_lab.hashing import config_hash, submission_hash
from school_lab.models import (
    AIDeclaration,
    AnalysisContext,
    AnalysisJob,
    AnalysisReport,
    Finding,
    JobStatus,
    Submission,
)
from school_lab.repositories import SubmissionRepository

TERMINAL_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {"succeeded", "failed", "cancelled", "timed_out"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobPersistence(Protocol):
    def create_job(self, job: AnalysisJob) -> AnalysisJob: ...

    def get_job(self, job_id: str) -> AnalysisJob | None: ...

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
    ) -> tuple[AnalysisJob, AnalysisReport]: ...


class ControllableAnalyzer:
    def __init__(
        self,
        *,
        analyzer_id: str = "controllable",
        analyzer_version: str = "1.0",
        delay_seconds: float = 0.0,
        gate_event: threading.Event | None = None,
        started_event: threading.Event | None = None,
        barrier: threading.Barrier | None = None,
        fail_with: Exception | None = None,
        hang: bool = False,
    ) -> None:
        self.analyzer_id = analyzer_id
        self.analyzer_version = analyzer_version
        self.delay_seconds = delay_seconds
        self.gate_event = gate_event
        self.started_event = started_event
        self.barrier = barrier
        self.fail_with = fail_with
        self.hang = hang

        self._lock = threading.Lock()
        self.active_count = 0
        self.max_active_count = 0
        self.completed_calls = 0

    def _wait_cancellable(self, seconds: float, cancel_event: threading.Event | None) -> bool:
        if cancel_event is not None:
            return cancel_event.wait(timeout=seconds)
        time.sleep(seconds)
        return False

    def analyze(
        self,
        submission: Submission,
        context: AnalysisContext,
        *,
        cancel_event: threading.Event | None = None,
    ) -> AnalysisReport:
        with self._lock:
            self.active_count += 1
            if self.active_count > self.max_active_count:
                self.max_active_count = self.active_count
        try:
            if self.started_event is not None:
                self.started_event.set()
            if self.barrier is not None:
                self.barrier.wait(timeout=5.0)
            if self.gate_event is not None:
                while not self.gate_event.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        raise AnalysisFailure("Выполнение отменено")
                    self.gate_event.wait(timeout=0.01)
            if self.hang:
                while True:
                    if self._wait_cancellable(0.02, cancel_event):
                        raise AnalysisFailure("Выполнение прервано по отмене или тайм-ауту")
            if self.delay_seconds > 0:
                if self._wait_cancellable(self.delay_seconds, cancel_event):
                    raise AnalysisFailure("Выполнение отменено")
            if self.fail_with is not None:
                raise self.fail_with

            finding = Finding(
                kind="rubric_feedback",
                score=None,
                evidence=(),
                explanation=f"Анализ {self.analyzer_id} завершён для {submission.submission_id}.",
            )
            report = make_report(
                submission,
                context,
                self.analyzer_id,
                self.analyzer_version,
                (finding,),
            )
            with self._lock:
                self.completed_calls += 1
            return report
        finally:
            with self._lock:
                self.active_count -= 1


@dataclass(slots=True)
class _QueuedWork:
    job_id: str
    submission: Submission
    analyzer_name: str
    context: AnalysisContext
    timeout: float


class BoundedJobExecutor:
    """Bounded async job executor adapting synchronous analyzers via ThreadPoolExecutor.

    Error policy: collect-errors — one failed/cancelled/timed-out job does not cancel
    or lose results of remaining jobs.
    """

    def __init__(
        self,
        repository: SubmissionRepository,
        registry: AnalyzerRegistry,
        *,
        concurrency_limit: int = 3,
        queue_limit: int = 16,
        job_timeout: float = 5.0,
        persistence: JobPersistence | None = None,
    ) -> None:
        if concurrency_limit < 1:
            raise ValueError("concurrency_limit must be >= 1")
        if queue_limit < 1:
            raise ValueError("queue_limit must be >= 1")
        if job_timeout <= 0:
            raise ValueError("job_timeout must be > 0")

        self.repository = repository
        self.registry = registry
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self.job_timeout = job_timeout
        self._persistence = persistence

        self._queue: asyncio.Queue[_QueuedWork | None] = asyncio.Queue(maxsize=queue_limit)
        self._pool = ThreadPoolExecutor(
            max_workers=concurrency_limit,
            thread_name_prefix="school-lab-worker",
        )
        self._workers: list[asyncio.Task[None]] = []
        self._jobs: dict[str, AnalysisJob] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._done_events: dict[str, asyncio.Event] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._active_tasks: dict[str, asyncio.Task[AnalysisReport]] = {}
        self._started = False
        self._closed = False

    async def __aenter__(self) -> BoundedJobExecutor:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.shutdown()

    async def start(self) -> None:
        if self._closed:
            raise AnalysisFailure("Исполнитель уже остановлен")
        if self._started:
            return
        self._started = True
        self._workers = [
            asyncio.create_task(self._worker_loop(), name=f"job-worker-{i}")
            for i in range(self.concurrency_limit)
        ]

    def get_job(self, job_id: str) -> AnalysisJob | None:
        if self._persistence is not None:
            persisted = self._persistence.get_job(job_id)
            if persisted is not None:
                return persisted
        return self._jobs.get(job_id)

    def get_report(self, job_id: str) -> AnalysisReport | None:
        return self._reports.get(job_id)

    def list_jobs(self) -> list[AnalysisJob]:
        return list(self._jobs.values())

    def submit(
        self,
        submission_id: str,
        analyzer_name: str,
        context: AnalysisContext,
        *,
        idempotency_key: str | None = None,
        timeout: float | None = None,
        attempt_no: int = 1,
    ) -> AnalysisJob:
        if self._closed:
            raise AnalysisFailure("Исполнитель остановлен; постановка новых заданий запрещена")

        submission = self.repository.get(submission_id)
        if submission is None:
            raise AnalysisFailure(f"Сдача {submission_id!r} не найдена в репозитории")
        if submission.assignment_id != context.assignment.assignment_id:
            raise AnalysisFailure("Контекст относится к другому заданию")
        if analyzer_name not in self.registry.names():
            raise AnalysisFailure(f"Неизвестный анализатор: {analyzer_name}")

        job = AnalysisJob(
            job_id=str(uuid4()),
            submission_id=submission.submission_id,
            submission_hash=submission_hash(submission),
            analyzer_id=analyzer_name,
            config_hash=config_hash(context),
            status="queued",
            attempt_no=attempt_no,
            created_at=_utc_now_iso(),
            idempotency_key=idempotency_key,
        )

        if self._persistence is not None:
            stored = self._persistence.create_job(job)
            if stored.job_id != job.job_id:
                self._jobs[stored.job_id] = stored
                return stored
            job = stored

        if self._queue.full():
            if self._persistence is not None:
                self._persistence.update_job_status(
                    job.job_id,
                    "failed",
                    finished_at=_utc_now_iso(),
                    error_code="queue_full",
                    error_message="Очередь заданий переполнена",
                )
            raise QueueFullError(
                f"Очередь заданий переполнена (queue_limit={self.queue_limit})"
            )

        self._jobs[job.job_id] = job
        self._done_events[job.job_id] = asyncio.Event()
        self._cancel_events[job.job_id] = threading.Event()
        work = _QueuedWork(
            job_id=job.job_id,
            submission=submission,
            analyzer_name=analyzer_name,
            context=context,
            timeout=self.job_timeout if timeout is None else timeout,
        )
        try:
            self._queue.put_nowait(work)
        except asyncio.QueueFull as exc:
            raise QueueFullError(
                f"Очередь заданий переполнена (queue_limit={self.queue_limit})"
            ) from exc
        return job

    def _set_job(
        self,
        job_id: str,
        status: JobStatus,
        *,
        started_at: str | None = None,
        finished_at: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> AnalysisJob:
        current = self._jobs[job_id]
        updated = replace(
            current,
            status=status,
            started_at=current.started_at if started_at is None else started_at,
            finished_at=current.finished_at if finished_at is None else finished_at,
            error_code=error_code,
            error_message=error_message,
        )
        if self._persistence is not None:
            updated = self._persistence.update_job_status(
                job_id,
                status,
                started_at=started_at,
                finished_at=finished_at,
                error_code=error_code,
                error_message=error_message,
            )
        self._jobs[job_id] = updated
        if status in TERMINAL_JOB_STATUSES:
            event = self._done_events.get(job_id)
            if event is not None:
                event.set()
        return updated

    def cancel(self, job_id: str) -> AnalysisJob:
        job = self._jobs.get(job_id)
        if job is None:
            raise AnalysisFailure(f"Задание {job_id!r} не найдено")
        if job.status in TERMINAL_JOB_STATUSES:
            return job

        cancel_flag = self._cancel_events.get(job_id)
        if cancel_flag is not None:
            cancel_flag.set()

        if job.status == "queued":
            return self._set_job(
                job_id,
                "cancelled",
                finished_at=_utc_now_iso(),
                error_code="cancelled",
                error_message="Задание отменено до старта",
            )

        active = self._active_tasks.get(job_id)
        if active is not None and not active.done():
            active.cancel()
        return job

    async def wait_job(self, job_id: str) -> AnalysisJob:
        event = self._done_events.get(job_id)
        if event is not None:
            await event.wait()
        job = self.get_job(job_id)
        if job is None:
            raise AnalysisFailure(f"Задание {job_id!r} не найдено")
        return job

    async def wait_all(self) -> list[AnalysisJob]:
        if self._done_events:
            await asyncio.gather(*(ev.wait() for ev in self._done_events.values()))
        return [self._jobs[jid] for jid in self._jobs]

    def _invoke_sync_analyzer(
        self,
        analyzer: Analyzer,
        submission: Submission,
        context: AnalysisContext,
        cancel_event: threading.Event,
    ) -> AnalysisReport:
        if isinstance(analyzer, ControllableAnalyzer):
            return analyzer.analyze(submission, context, cancel_event=cancel_event)
        return analyzer.analyze(submission, context)

    async def _execute_work(self, work: _QueuedWork) -> None:
        job = self._jobs[work.job_id]
        if job.status == "cancelled":
            return

        cancel_event = self._cancel_events[work.job_id]
        self._set_job(work.job_id, "running", started_at=_utc_now_iso())

        loop = asyncio.get_running_loop()
        analyzer = self.registry.create(work.analyzer_name)
        exec_future = loop.run_in_executor(
            self._pool,
            self._invoke_sync_analyzer,
            analyzer,
            work.submission,
            work.context,
            cancel_event,
        )
        inner_task: asyncio.Task[AnalysisReport] = asyncio.ensure_future(exec_future)
        self._active_tasks[work.job_id] = inner_task

        try:
            report = await asyncio.wait_for(asyncio.shield(inner_task), timeout=work.timeout)
        except asyncio.TimeoutError:
            cancel_event.set()
            inner_task.cancel()
            try:
                await inner_task
            except (asyncio.CancelledError, Exception):
                pass
            self._set_job(
                work.job_id,
                "timed_out",
                finished_at=_utc_now_iso(),
                error_code="timed_out",
                error_message=f"Превышен тайм-аут выполнения ({work.timeout} с)",
            )
            return
        except asyncio.CancelledError:
            cancel_event.set()
            inner_task.cancel()
            try:
                await inner_task
            except (asyncio.CancelledError, Exception):
                pass
            self._set_job(
                work.job_id,
                "cancelled",
                finished_at=_utc_now_iso(),
                error_code="cancelled",
                error_message="Задание отменено во время выполнения",
            )
            if self._closed:
                raise
            return
        except Exception as exc:
            if cancel_event.is_set():
                self._set_job(
                    work.job_id,
                    "cancelled",
                    finished_at=_utc_now_iso(),
                    error_code="cancelled",
                    error_message="Задание отменено во время выполнения",
                )
            else:
                self._set_job(
                    work.job_id,
                    "failed",
                    finished_at=_utc_now_iso(),
                    error_code=type(exc).__name__,
                    error_message=str(exc),
                )
            return
        finally:
            self._active_tasks.pop(work.job_id, None)

        if cancel_event.is_set():
            self._set_job(
                work.job_id,
                "cancelled",
                finished_at=_utc_now_iso(),
                error_code="cancelled",
                error_message="Задание отменено во время выполнения",
            )
            return

        try:
            validate_report(report, work.submission, work.context)
            if (
                report.analyzer_id != analyzer.analyzer_id
                or report.analyzer_version != analyzer.analyzer_version
            ):
                raise AnalysisFailure("Метаданные отчёта не соответствуют анализатору")
            finished_at = _utc_now_iso()
            if self._persistence is not None:
                updated_job, saved_report = self._persistence.complete_job_with_report(
                    work.job_id,
                    report,
                    finished_at,
                )
                self._jobs[work.job_id] = updated_job
                self._reports[work.job_id] = saved_report
                self._done_events[work.job_id].set()
            else:
                updated_job = replace(
                    self._jobs[work.job_id],
                    status="succeeded",
                    finished_at=finished_at,
                    report_id=report.report_id,
                )
                self._jobs[work.job_id] = updated_job
                self._reports[work.job_id] = report
                self._done_events[work.job_id].set()
        except Exception as exc:
            self._set_job(
                work.job_id,
                "failed",
                finished_at=_utc_now_iso(),
                error_code=type(exc).__name__,
                error_message=str(exc),
            )

    async def _worker_loop(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if item is None:
                    return
                await self._execute_work(item)
            finally:
                self._queue.task_done()

    async def shutdown(self, *, cancel_pending: bool = False) -> None:
        if self._closed:
            return
        self._closed = True

        if cancel_pending:
            for job_id, job in list(self._jobs.items()):
                if job.status not in TERMINAL_JOB_STATUSES:
                    self.cancel(job_id)
            for worker in self._workers:
                worker.cancel()
        else:
            for _ in self._workers:
                await self._queue.put(None)

        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()

        self._pool.shutdown(wait=True, cancel_futures=cancel_pending)

    @property
    def active_worker_count(self) -> int:
        return sum(1 for task in self._workers if not task.done())


def run_batch_jobs(
    repository: SubmissionRepository,
    registry: AnalyzerRegistry,
    requests: Sequence[tuple[str, str, AnalysisContext, str | None]],
    *,
    concurrency_limit: int = 3,
    queue_limit: int = 32,
    job_timeout: float = 5.0,
    persistence: JobPersistence | None = None,
) -> tuple[list[AnalysisJob], dict[str, AnalysisReport]]:
    async def _run() -> tuple[list[AnalysisJob], dict[str, AnalysisReport]]:
        async with BoundedJobExecutor(
            repository,
            registry,
            concurrency_limit=concurrency_limit,
            queue_limit=queue_limit,
            job_timeout=job_timeout,
            persistence=persistence,
        ) as executor:
            submitted_ids: list[str] = []
            for sid, analyzer_name, ctx, idem_key in requests:
                job = executor.submit(
                    sid,
                    analyzer_name,
                    ctx,
                    idempotency_key=idem_key,
                )
                submitted_ids.append(job.job_id)
            await executor.wait_all()
            jobs = [executor.get_job(jid) for jid in submitted_ids]
            final_jobs = [j for j in jobs if j is not None]
            reports = {
                jid: rep
                for jid in submitted_ids
                if (rep := executor.get_report(jid)) is not None
            }
            return final_jobs, reports

    return asyncio.run(_run())


def cpu_heavy_analysis_task(code: str, allowed_template: str, rounds: int = 80) -> int:
    """Picklable CPU-bound analysis task for ProcessPoolExecutor benchmarking."""
    sub = Submission(
        schema_version=1,
        submission_id="bench",
        student_id="student",
        assignment_id="assignment-01",
        submitted_at="2026-09-10T10:00:00+03:00",
        text="bench",
        code=code,
        template_id="template-01",
        ai_declaration=AIDeclaration(False, None, None, True),
    )
    total = 0
    for _ in range(rounds):
        tok = extract_token_features(sub, allowed_template)
        ast_f = extract_ast_features(sub, allowed_template)
        total += len(tok.ngrams) + len(ast_f.ngrams)
    return total
