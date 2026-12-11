from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from school_lab.analyzers import LengthAnalyzer, build_default_registry
from school_lab.errors import SubmissionError
from school_lab.executor import run_batch_jobs
from school_lab.hashing import config_hash, submission_hash
from school_lab.models import AnalysisContext, AnalysisJob, Assignment
from school_lab.parsing import parse_submission
from school_lab.storage import InMemoryLabStorage, LabStorage, SQLiteLabStorage
from tests.helpers import DATA_DIR, PROJECT_ROOT, sample_raw_submission


class StorageContractMixin:
    storage: LabStorage

    def setUp_common(self) -> None:
        self.submission = parse_submission(sample_raw_submission())
        self.storage.add(self.submission)
        self.assignment = Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        self.context = AnalysisContext(assignment=self.assignment)

    def _make_job(
        self,
        job_id: str,
        *,
        analyzer_id: str = "length",
        cfg_hash: str | None = None,
        idem_key: str | None = None,
    ) -> AnalysisJob:
        return AnalysisJob(
            job_id=job_id,
            submission_id=self.submission.submission_id,
            submission_hash=submission_hash(self.submission),
            analyzer_id=analyzer_id,
            config_hash=config_hash(self.context) if cfg_hash is None else cfg_hash,
            status="queued",
            attempt_no=1,
            created_at="2026-09-10T10:00:00+00:00",
            idempotency_key=idem_key,
        )

    def test_contract_submission_immutability_and_duplicate_conflict(self) -> None:
        self.assertEqual(self.storage.get("sub-001"), self.submission)
        with self.assertRaises(SubmissionError) as ctx:
            self.storage.add(self.submission)
        self.assertEqual(ctx.exception.code, "conflict")

    def test_contract_idempotency_repeat_conflict_and_retry_history(self) -> None:
        first = self.storage.create_job(self._make_job("job-1", idem_key="idem-A"))
        repeat = self.storage.create_job(self._make_job("job-2", idem_key="idem-A"))
        self.assertEqual(repeat.job_id, first.job_id)
        self.assertEqual(repeat.attempt_no, 1)

        with self.assertRaises(SubmissionError) as ctx:
            self.storage.create_job(
                self._make_job("job-3", analyzer_id="template", idem_key="idem-A")
            )
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertEqual(ctx.exception.field, "idempotency_key")

        # Mark first attempt failed, then retry with a new idempotency key -> attempt_no=2, history kept
        self.storage.update_job_status(
            first.job_id,
            "failed",
            finished_at="2026-09-10T10:01:00+00:00",
            error_code="RuntimeError",
            error_message="boom",
        )
        retry = self.storage.create_job(self._make_job("job-4", idem_key="idem-B"))
        self.assertEqual(retry.attempt_no, 2)
        history = self.storage.list_jobs(submission_id="sub-001")
        self.assertEqual([(j.job_id, j.status, j.attempt_no) for j in history], [
            ("job-1", "failed", 1),
            ("job-4", "queued", 2),
        ])

    def test_contract_atomic_completion_and_rollback_on_save_error(self) -> None:
        job = self.storage.create_job(self._make_job("job-atomic", idem_key="idem-atomic"))
        self.storage.update_job_status(job.job_id, "running", started_at="2026-09-10T10:00:01+00:00")
        report = LengthAnalyzer().analyze(self.submission, self.context)

        def _inject_failure() -> None:
            raise RuntimeError("simulated disk failure before commit")

        with self.assertRaises(RuntimeError):
            self.storage.complete_job_with_report(
                job.job_id,
                report,
                "2026-09-10T10:00:02+00:00",
                before_commit=_inject_failure,
            )

        # Rollback must guarantee: job is NOT succeeded and NO report was persisted
        after_rollback = self.storage.get_job(job.job_id)
        assert after_rollback is not None
        self.assertEqual(after_rollback.status, "running")
        self.assertIsNone(after_rollback.report_id)
        self.assertIsNone(self.storage.get_report(report.report_id))
        self.assertIsNone(self.storage.get_report_by_job(job.job_id))

        # Now commit cleanly
        completed_job, saved_report = self.storage.complete_job_with_report(
            job.job_id,
            report,
            "2026-09-10T10:00:03+00:00",
        )
        self.assertEqual(completed_job.status, "succeeded")
        self.assertEqual(completed_job.report_id, saved_report.report_id)
        self.assertEqual(self.storage.get_report_by_job(job.job_id), saved_report)

    def test_contract_recover_incomplete_jobs_on_restart(self) -> None:
        q_job = self.storage.create_job(self._make_job("job-q", idem_key="k-q"))
        r_job = self.storage.create_job(self._make_job("job-r", idem_key="k-r"))
        self.storage.update_job_status(r_job.job_id, "running", started_at="2026-09-10T10:00:01+00:00")

        recovered = self.storage.recover_incomplete_jobs()
        self.assertEqual({j.job_id for j in recovered}, {q_job.job_id, r_job.job_id})
        for jid in (q_job.job_id, r_job.job_id):
            reloaded = self.storage.get_job(jid)
            assert reloaded is not None
            self.assertEqual(reloaded.status, "failed")
            self.assertEqual(reloaded.error_code, "interrupted_on_restart")
        self.assertEqual(self.storage.get("sub-001"), self.submission)


class TestInMemoryStorageContract(StorageContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.storage = InMemoryLabStorage()
        self.setUp_common()

    def tearDown(self) -> None:
        self.storage.close()


class TestSQLiteStorageContract(StorageContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lab3.db"
        self.storage = SQLiteLabStorage(self.db_path)
        self.setUp_common()

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()


class TestSQLiteRestartAndCrossProcessCLI(unittest.TestCase):
    def test_sqlite_persists_across_reopen_and_recovers_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            sub = parse_submission(sample_raw_submission())
            ctx = AnalysisContext(
                assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
            )

            with SQLiteLabStorage(db_path) as s1:
                s1.add(sub)
                jobs, _ = run_batch_jobs(
                    s1,
                    build_default_registry(),
                    [(sub.submission_id, "length", ctx, "key-persist-1")],
                    concurrency_limit=2,
                    queue_limit=8,
                    persistence=s1,
                )
                done_job = jobs[0]
                self.assertEqual(done_job.status, "succeeded")

                # Leave one incomplete running job before simulated crash/close
                orphan = s1.create_job(
                    AnalysisJob(
                        job_id="job-interrupted",
                        submission_id=sub.submission_id,
                        submission_hash=submission_hash(sub),
                        analyzer_id="template",
                        config_hash=config_hash(ctx),
                        status="running",
                        attempt_no=1,
                        created_at="2026-09-10T10:00:00+00:00",
                        started_at="2026-09-10T10:00:01+00:00",
                        idempotency_key="key-orphan",
                    )
                )
                self.assertEqual(orphan.status, "running")

            # Reopen in a fresh storage instance
            with SQLiteLabStorage(db_path) as s2:
                self.assertEqual(s2.get(sub.submission_id), sub)
                recovered = s2.recover_incomplete_jobs()
                self.assertEqual([j.job_id for j in recovered], ["job-interrupted"])

                reloaded_done = s2.get_job(done_job.job_id)
                assert reloaded_done is not None
                self.assertEqual(reloaded_done.status, "succeeded")
                reloaded_report = s2.get_report_by_job(done_job.job_id)
                self.assertIsNotNone(reloaded_report)
                assert reloaded_report is not None
                self.assertEqual(reloaded_report.submission_id, sub.submission_id)

    def test_cli_submit_analyze_status_report_across_separate_processes(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")

        def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "school_lab", *args],
                cwd=PROJECT_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cli_state.db")

            # Process 1: submit
            p1 = run_cli("submit", str(DATA_DIR / "submissions.jsonl"), "--db", db_path)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertEqual(len(json.loads(p1.stdout)["accepted"]), 12)

            # Process 2: analyze sub-001 with idempotency key
            p2 = run_cli(
                "analyze",
                "--db", db_path,
                "--assignments", str(DATA_DIR / "assignments.json"),
                "--submission-id", "sub-001",
                "--analyzer", "length",
                "--idempotency-key", "cli-idem-001",
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            jobs_p2 = json.loads(p2.stdout)["jobs"]
            self.assertEqual(len(jobs_p2), 1)
            job_id = jobs_p2[0]["job_id"]
            self.assertEqual(jobs_p2[0]["status"], "succeeded")

            # Process 3: repeat analyze with same idempotency key -> returns same job_id
            p3 = run_cli(
                "analyze",
                "--db", db_path,
                "--assignments", str(DATA_DIR / "assignments.json"),
                "--submission-id", "sub-001",
                "--analyzer", "length",
                "--idempotency-key", "cli-idem-001",
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            self.assertEqual(json.loads(p3.stdout)["jobs"][0]["job_id"], job_id)

            # Process 4: status in a brand-new process sees persisted succeeded job
            p4 = run_cli("status", "--db", db_path, "--job-id", job_id)
            self.assertEqual(p4.returncode, 0, p4.stderr)
            self.assertEqual(json.loads(p4.stdout)["status"], "succeeded")

            # Process 5: report in a brand-new process opens saved AnalysisReport
            p5 = run_cli("report", "--db", db_path, "--job-id", job_id)
            self.assertEqual(p5.returncode, 0, p5.stderr)
            rep = json.loads(p5.stdout)
            self.assertEqual(rep["submission_id"], "sub-001")
            self.assertEqual(rep["analyzer_id"], "length")


if __name__ == "__main__":
    unittest.main()
