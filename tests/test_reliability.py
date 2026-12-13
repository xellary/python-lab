from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest

from school_lab.analyzers import AnalyzerRegistry, LengthAnalyzer, make_report
from school_lab.errors import PermanentError, TransientError
from school_lab.models import AnalysisContext, Assignment, Finding
from school_lab.parsing import parse_submission
from school_lab.reliability import (
    ReliablePipelineRunner,
    RetryPolicy,
    SimulatedCrashError,
    StructuredEventLogger,
)
from school_lab.storage import SQLiteLabStorage
from tests.helpers import sample_raw_submission


class TestReliabilityRetriesAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lab4.db"
        self.assignment = Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        self.context = AnalysisContext(assignment=self.assignment)
        self.sub1 = parse_submission(sample_raw_submission(submission_id="sub-001", student_id="student-001"))
        self.sub2 = parse_submission(sample_raw_submission(submission_id="sub-002", student_id="student-002"))
        with SQLiteLabStorage(self.db_path) as storage:
            storage.add(self.sub1)
            storage.add(self.sub2)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_permanent_error_is_not_retried_and_transient_retries_with_backoff_jitter(self) -> None:
        perm_calls = 0
        trans_calls = 0
        exhausted_calls = 0

        class PermanentFailPlugin:
            analyzer_id = "perm_fail"
            analyzer_version = "1.0"

            def analyze(self, submission, context):
                nonlocal perm_calls
                perm_calls += 1
                raise PermanentError("unsupported construct token=secret-123")

        class FlakyPlugin:
            analyzer_id = "flaky"
            analyzer_version = "1.2"

            def analyze(self, submission, context):
                nonlocal trans_calls
                trans_calls += 1
                if trans_calls < 3:
                    raise TransientError("temporary unavailable Bearer topsecretvalue")
                return make_report(
                    submission,
                    context,
                    self.analyzer_id,
                    self.analyzer_version,
                    (Finding("rubric_feedback", None, (), "Успешно после повтора"),),
                )

        class AlwaysUnavailablePlugin:
            analyzer_id = "down"
            analyzer_version = "1.0"

            def analyze(self, submission, context):
                nonlocal exhausted_calls
                exhausted_calls += 1
                raise TransientError("dependency down password=qwerty")

        registry = AnalyzerRegistry()
        registry.register("perm_fail", PermanentFailPlugin)
        registry.register("flaky", FlakyPlugin)
        registry.register("down", AlwaysUnavailablePlugin)
        registry.register("length", LengthAnalyzer)

        recorded_sleeps: list[float] = []
        policy = RetryPolicy(
            max_attempts=3,
            base_backoff_sec=0.1,
            max_backoff_sec=1.0,
            jitter_ratio=0.5,
            rng=lambda: 0.5,
            sleep_fn=recorded_sleeps.append,
        )
        log_buf = io.StringIO()
        logger = StructuredEventLogger(stream=log_buf)

        with SQLiteLabStorage(self.db_path) as storage:
            runner = ReliablePipelineRunner(storage, registry, retry_policy=policy, event_logger=logger)
            result = runner.run(
                [
                    ("sub-001", "perm_fail", self.context),
                    ("sub-001", "flaky", self.context),
                    ("sub-001", "down", self.context),
                    ("sub-002", "length", self.context),
                ],
                correlation_id="corr-test-1",
            )

        self.assertEqual(perm_calls, 1)
        self.assertEqual(trans_calls, 3)
        self.assertEqual(exhausted_calls, 3)
        self.assertEqual(len(result.processed_jobs), 2)
        self.assertEqual(len(result.failed_jobs), 2)
        self.assertEqual(result.total_retries, 4)
        # Deterministic delays: attempt 1 -> 0.1 * (1 + 0.25) = 0.125, attempt 2 -> 0.2 * 1.25 = 0.25
        self.assertEqual([round(d, 4) for d in recorded_sleeps], [0.125, 0.25, 0.125, 0.25])

        # Structured log verification and secret/code redaction
        log_text = log_buf.getvalue()
        self.assertNotIn("def solve(", log_text)
        self.assertNotIn("secret-123", log_text)
        self.assertNotIn("topsecretvalue", log_text)
        self.assertNotIn("qwerty", log_text)
        lines = [json.loads(line) for line in log_text.strip().splitlines()]
        required_keys = {
            "correlation_id",
            "job_id",
            "attempt_no",
            "status",
            "duration_ms",
            "error_code",
            "analyzer_version",
        }
        for event in lines:
            self.assertTrue(required_keys.issubset(event.keys()))
            self.assertEqual(event["correlation_id"], "corr-test-1")

        # Diagnostic report must also have redacted secrets
        diag_json = json.dumps(result.diagnostics, ensure_ascii=False)
        self.assertNotIn("secret-123", diag_json)
        self.assertNotIn("qwerty", diag_json)
        self.assertIn("[REDACTED]", diag_json)

    def test_crash_after_compute_before_save_and_recovery_on_restart(self) -> None:
        registry = AnalyzerRegistry()
        registry.register("length", LengthAnalyzer)

        with SQLiteLabStorage(self.db_path) as s1:
            runner1 = ReliablePipelineRunner(s1, registry)
            with self.assertRaises(SimulatedCrashError):
                runner1.run(
                    [("sub-001", "length", self.context)],
                    crash_after_compute=lambda sid: sid == "sub-001",
                )
            # Before restart: job stuck in running, zero reports saved
            jobs_mid = s1.list_jobs("sub-001")
            self.assertEqual(len(jobs_mid), 1)
            self.assertEqual(jobs_mid[0].status, "running")
            self.assertEqual(s1.list_reports("sub-001"), [])

        # Restart in a fresh storage connection and resume pipeline
        with SQLiteLabStorage(self.db_path) as s2:
            runner2 = ReliablePipelineRunner(s2, registry)
            res2 = runner2.run([("sub-001", "length", self.context)])
            self.assertEqual(len(res2.recovered_jobs), 1)
            self.assertEqual(len(res2.processed_jobs), 1)
            # History preserved (1 interrupted attempt + 1 succeeded attempt), exactly 1 canonical report
            jobs_after = s2.list_jobs("sub-001")
            self.assertEqual([j.status for j in jobs_after], ["failed", "succeeded"])
            self.assertEqual([j.attempt_no for j in jobs_after], [1, 2])
            self.assertEqual(len(s2.list_reports("sub-001")), 1)

    def test_crash_after_save_before_ack_and_idempotent_replay(self) -> None:
        registry = AnalyzerRegistry()
        registry.register("length", LengthAnalyzer)

        with SQLiteLabStorage(self.db_path) as s1:
            runner1 = ReliablePipelineRunner(s1, registry)
            with self.assertRaises(SimulatedCrashError):
                runner1.run(
                    [("sub-001", "length", self.context)],
                    crash_after_save_before_ack=lambda sid: sid == "sub-001",
                )
            self.assertEqual(len(s1.list_reports("sub-001")), 1)

        # Restart and replay pipeline -> must skip already completed job, no duplicate canonical report
        with SQLiteLabStorage(self.db_path) as s2:
            runner2 = ReliablePipelineRunner(s2, registry)
            res2 = runner2.run([("sub-001", "length", self.context)])
            self.assertEqual(len(res2.skipped_completed), 1)
            self.assertEqual(res2.processed_jobs, ())
            self.assertEqual(len(s2.list_reports("sub-001")), 1)

            # Direct idempotent repeat write for the same job_id returns same canonical report
            job = s2.list_jobs("sub-001")[0]
            canonical = s2.get_report_by_job(job.job_id)
            assert canonical is not None
            new_rep = LengthAnalyzer().analyze(self.sub1, self.context)
            same_job, same_rep = s2.complete_job_with_report(
                job.job_id,
                new_rep,
                "2026-12-13T12:00:00+00:00",
            )
            self.assertEqual(same_job.job_id, job.job_id)
            self.assertEqual(same_rep.report_id, canonical.report_id)
            self.assertEqual(len(s2.list_reports("sub-001")), 1)


if __name__ == "__main__":
    unittest.main()
