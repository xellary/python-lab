from __future__ import annotations

import asyncio
import threading
import unittest

from school_lab.analyzers import AnalyzerRegistry, LengthAnalyzer
from school_lab.errors import AnalysisFailure, QueueFullError
from school_lab.executor import BoundedJobExecutor, ControllableAnalyzer, run_batch_jobs
from school_lab.models import AnalysisContext, Assignment
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import SubmissionService
from tests.helpers import sample_raw_submission


class TestBoundedJobExecutor(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemorySubmissionRepository()
        self.sub_service = SubmissionService(self.repo)
        for i in range(25):
            self.sub_service.accept(
                sample_raw_submission(
                    submission_id=f"job-sub-{i:02d}",
                    student_id=f"student-{i:02d}",
                )
            )
        self.context = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        )

    def test_twenty_jobs_respect_concurrency_limit_of_three(self) -> None:
        barrier = threading.Barrier(3)

        class BarrierOnceAnalyzer(ControllableAnalyzer):
            def __init__(self) -> None:
                super().__init__(analyzer_id="ctrl", barrier=barrier)
                self._b_lock = threading.Lock()
                self._barrier_entries = 0

            def analyze(self, submission, context, *, cancel_event=None):
                with self._b_lock:
                    self._barrier_entries += 1
                    if self._barrier_entries > 3:
                        self.barrier = None
                return super().analyze(submission, context, cancel_event=cancel_event)

        shared = BarrierOnceAnalyzer()
        registry = AnalyzerRegistry()
        registry.register("ctrl", lambda: shared)

        async def _run() -> list[str]:
            async with BoundedJobExecutor(
                self.repo,
                registry,
                concurrency_limit=3,
                queue_limit=25,
                job_timeout=5.0,
            ) as executor:
                jobs = [
                    executor.submit(f"job-sub-{i:02d}", "ctrl", self.context)
                    for i in range(20)
                ]
                final = await executor.wait_all()
                self.assertEqual(len(final), 20)
                self.assertEqual(len(jobs), 20)
                return [j.status for j in final]

        statuses = asyncio.run(_run())
        self.assertTrue(all(st == "succeeded" for st in statuses))
        self.assertEqual(shared.completed_calls, 20)
        self.assertEqual(shared.max_active_count, 3)
        self.assertEqual(shared.active_count, 0)

    def test_queue_overflow_rejects_cleanly_and_preserves_submission(self) -> None:
        gate = threading.Event()
        started = threading.Event()
        shared = ControllableAnalyzer(analyzer_id="slow", gate_event=gate, started_event=started)
        registry = AnalyzerRegistry()
        registry.register("slow", lambda: shared)
        stored_before = self.repo.get("job-sub-03")

        async def _run() -> None:
            async with BoundedJobExecutor(
                self.repo,
                registry,
                concurrency_limit=1,
                queue_limit=2,
                job_timeout=5.0,
            ) as executor:
                # 1st job enters worker and blocks on gate
                executor.submit("job-sub-00", "slow", self.context)
                await asyncio.to_thread(started.wait, 2.0)
                # Next 2 fill queue_limit=2
                executor.submit("job-sub-01", "slow", self.context)
                executor.submit("job-sub-02", "slow", self.context)
                # 4th job must be rejected with QueueFullError
                with self.assertRaises(QueueFullError):
                    executor.submit("job-sub-03", "slow", self.context)
                gate.set()
                results = await executor.wait_all()
                self.assertEqual([r.status for r in results], ["succeeded", "succeeded", "succeeded"])

        asyncio.run(_run())
        self.assertEqual(self.repo.get("job-sub-03"), stored_before)
        self.assertEqual(shared.active_count, 0)

    def test_cancel_before_start_and_during_execution(self) -> None:
        gate = threading.Event()
        started = threading.Event()
        shared = ControllableAnalyzer(analyzer_id="cancellable", gate_event=gate, started_event=started)
        registry = AnalyzerRegistry()
        registry.register("cancellable", lambda: shared)

        async def _run() -> tuple[str, str]:
            async with BoundedJobExecutor(
                self.repo,
                registry,
                concurrency_limit=1,
                queue_limit=5,
                job_timeout=5.0,
            ) as executor:
                running_job = executor.submit("job-sub-00", "cancellable", self.context)
                await asyncio.to_thread(started.wait, 2.0)

                queued_job = executor.submit("job-sub-01", "cancellable", self.context)
                cancelled_queued = executor.cancel(queued_job.job_id)
                self.assertEqual(cancelled_queued.status, "cancelled")

                executor.cancel(running_job.job_id)
                final_running = await executor.wait_job(running_job.job_id)
                final_queued = await executor.wait_job(queued_job.job_id)
                return final_running.status, final_queued.status

        running_status, queued_status = asyncio.run(_run())
        self.assertEqual(running_status, "cancelled")
        self.assertEqual(queued_status, "cancelled")
        self.assertEqual(shared.active_count, 0)

    def test_timeout_transitions_job_to_timed_out(self) -> None:
        hanging = ControllableAnalyzer(analyzer_id="hang", hang=True)
        registry = AnalyzerRegistry()
        registry.register("hang", lambda: hanging)

        async def _run() -> str:
            async with BoundedJobExecutor(
                self.repo,
                registry,
                concurrency_limit=1,
                queue_limit=4,
                job_timeout=0.08,
            ) as executor:
                job = executor.submit("job-sub-00", "hang", self.context)
                finished = await executor.wait_job(job.job_id)
                self.assertEqual(finished.error_code, "timed_out")
                return finished.status

        self.assertEqual(asyncio.run(_run()), "timed_out")
        self.assertEqual(hanging.active_count, 0)

    def test_collect_errors_policy_preserves_other_results(self) -> None:
        failing = ControllableAnalyzer(
            analyzer_id="failing",
            fail_with=RuntimeError("simulated adapter crash"),
        )
        registry = AnalyzerRegistry()
        registry.register("failing", lambda: failing)
        registry.register("length", LengthAnalyzer)

        jobs, reports = run_batch_jobs(
            self.repo,
            registry,
            [
                ("job-sub-00", "length", self.context, None),
                ("job-sub-01", "failing", self.context, None),
                ("job-sub-02", "length", self.context, None),
            ],
            concurrency_limit=2,
            queue_limit=10,
            job_timeout=5.0,
        )
        statuses = {j.submission_id: j.status for j in jobs}
        self.assertEqual(
            statuses,
            {"job-sub-00": "succeeded", "job-sub-01": "failed", "job-sub-02": "succeeded"},
        )
        self.assertEqual(len(reports), 2)

    def test_shutdown_leaves_no_active_workers_and_blocks_new_submissions(self) -> None:
        registry = AnalyzerRegistry()
        registry.register("length", LengthAnalyzer)

        async def _run() -> None:
            executor = BoundedJobExecutor(self.repo, registry, concurrency_limit=2, queue_limit=4)
            await executor.start()
            job = executor.submit("job-sub-00", "length", self.context)
            await executor.wait_job(job.job_id)
            await executor.shutdown()
            self.assertEqual(executor.active_worker_count, 0)
            with self.assertRaises(AnalysisFailure):
                executor.submit("job-sub-01", "length", self.context)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
