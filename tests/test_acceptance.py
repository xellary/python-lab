from __future__ import annotations

import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest

from school_lab.cli import main as cli_main
from school_lab.errors import SubmissionError
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import SubmissionService
from tests.helpers import DATA_DIR, sample_raw_submission


class TestSubmissionService(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemorySubmissionRepository()
        self.service = SubmissionService(self.repo)

    def test_accept_duplicate_and_conflict(self) -> None:
        raw = sample_raw_submission()
        first = self.service.accept(raw)
        self.assertEqual(first.status, "accepted")
        self.assertEqual(len(self.repo), 1)

        second = self.service.accept(copy.deepcopy(raw))
        self.assertEqual(second.status, "duplicate")
        self.assertEqual(second.content_hash, first.content_hash)
        self.assertEqual(len(self.repo), 1)

        stored_before = self.repo.get("sub-001")
        with self.assertRaises(SubmissionError) as ctx:
            self.service.accept(sample_raw_submission(code="def solve(x):\n    return 1\n"))
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertEqual(ctx.exception.field, "submission_id")
        self.assertEqual(self.repo.get("sub-001"), stored_before)
        self.assertEqual(len(self.repo), 1)

    def test_new_version_requires_new_submission_id(self) -> None:
        first = self.service.accept(sample_raw_submission(submission_id="sub-001"))
        second = self.service.accept(
            sample_raw_submission(
                submission_id="sub-001-v2",
                code="def solve(values):\n    return sum(v * v for v in values)\n",
            )
        )
        self.assertEqual(first.status, "accepted")
        self.assertEqual(second.status, "accepted")
        self.assertNotEqual(first.content_hash, second.content_hash)
        self.assertEqual(len(self.repo), 2)

    def test_invalid_submission_does_not_change_repository(self) -> None:
        for bad_student in ("", " ", None, 42):
            with self.subTest(student_id=bad_student):
                raw = sample_raw_submission(submission_id="sub-bad", student_id=bad_student)
                with self.assertRaises(SubmissionError) as ctx:
                    self.service.accept(raw)
                self.assertEqual(ctx.exception.code, "schema_error")
                self.assertIsNone(self.repo.get("sub-bad"))


class TestCliImport(unittest.TestCase):
    def test_cli_import_valid_corpus_returns_zero(self) -> None:
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = cli_main(["import", str(DATA_DIR / "submissions.jsonl")])
        self.assertEqual(code, 0)
        self.assertEqual(stderr_buf.getvalue(), "")
        payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(len(payload["accepted"]), 12)
        self.assertEqual(payload["duplicate"], [])
        self.assertEqual(payload["errors"], [])

    def test_cli_import_invalid_corpus_collects_all_errors(self) -> None:
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = cli_main(["import", str(DATA_DIR / "invalid_submissions.jsonl")])
        self.assertEqual(code, 1)
        self.assertEqual(stderr_buf.getvalue(), "")
        payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(payload["accepted"], [])
        self.assertEqual(len(payload["errors"]), 12)
        self.assertEqual(
            [err["line_no"] for err in payload["errors"]],
            list(range(1, 13)),
        )

    def test_cli_import_mixed_handles_corrupted_duplicate_and_conflict(self) -> None:
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = cli_main(["import", str(DATA_DIR / "mixed_submissions.jsonl")])
        self.assertEqual(code, 1)
        payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(payload["accepted"], ["sub-001", "sub-002"])
        self.assertEqual(payload["duplicate"], ["sub-001"])
        self.assertEqual(
            [(err["line_no"], err["code"]) for err in payload["errors"]],
            [(2, "invalid_json"), (4, "conflict")],
        )

    def test_cli_import_missing_file_returns_two(self) -> None:
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = cli_main(["import", str(DATA_DIR / "does_not_exist.jsonl")])
        self.assertEqual(code, 2)
        self.assertEqual(stdout_buf.getvalue(), "")
        err = json.loads(stderr_buf.getvalue())
        self.assertEqual(err["code"], "source_unavailable")


if __name__ == "__main__":
    unittest.main()
