from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import logging
import unittest

from school_lab.analyzers import (
    Analyzer,
    AnalyzerRegistry,
    LengthAnalyzer,
    TemplateAnalyzer,
    build_default_registry,
    make_report,
    nonempty_line_numbers,
    template_ranges,
    validate_report,
)
from school_lab.cli import main as cli_main
from school_lab.errors import AnalysisFailure
from school_lab.extensions import AIDeclarationAnalyzer
from school_lab.hashing import config_hash
from school_lab.models import (
    AIDeclaration,
    AnalysisContext,
    AnalysisReport,
    Assignment,
    Evidence,
    Finding,
    Submission,
)
from school_lab.parsing import load_assignments, parse_submission
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import AnalysisService, SubmissionService, import_source
from school_lab.sources import JSONLSource
from tests.helpers import DATA_DIR, sample_raw_submission


class AnalyzerContractMixin:
    """Shared contract test suite executed against every Analyzer implementation."""

    submission: Submission
    context: AnalysisContext

    def make_analyzer(self) -> Analyzer:
        raise NotImplementedError

    def test_contract_metadata_and_valid_report(self) -> None:
        analyzer = self.make_analyzer()
        self.assertTrue(analyzer.analyzer_id.strip())
        self.assertTrue(analyzer.analyzer_version.strip())

        first = analyzer.analyze(self.submission, self.context)
        second = analyzer.analyze(self.submission, self.context)

        validate_report(first, self.submission, self.context)
        validate_report(second, self.submission, self.context)

        self.assertEqual(first.analyzer_id, analyzer.analyzer_id)
        self.assertEqual(first.analyzer_version, analyzer.analyzer_version)
        self.assertEqual(first.findings, second.findings)
        self.assertEqual(first.submission_hash, second.submission_hash)
        self.assertEqual(first.config_hash, second.config_hash)
        self.assertNotEqual(first.report_id, second.report_id)


class TestLengthAnalyzerContract(AnalyzerContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.submission = parse_submission(sample_raw_submission())
        self.context = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        )

    def make_analyzer(self) -> Analyzer:
        return LengthAnalyzer()


class TestTemplateAnalyzerContract(AnalyzerContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.submission = parse_submission(sample_raw_submission())
        self.context = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        )

    def make_analyzer(self) -> Analyzer:
        return TemplateAnalyzer()


class TestAIDeclarationAnalyzerContract(AnalyzerContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.submission = parse_submission(sample_raw_submission())
        self.context = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        )

    def make_analyzer(self) -> Analyzer:
        return AIDeclarationAnalyzer()


class TestAnalyzerSemantics(unittest.TestCase):
    def setUp(self) -> None:
        self.assignment = Assignment(
            assignment_id="assignment-01",
            allowed_template="from typing import Iterable\n\ndef solve(values: Iterable[int]) -> int:\n",
            requirements=("Наличие функции solve",),
        )
        self.context = AnalysisContext(assignment=self.assignment)

    def test_length_analyzer_counts_original_line_numbers_with_blanks(self) -> None:
        submission = parse_submission(
            sample_raw_submission(
                text="\nпервая строка\n   \nвторая строка\n",
                code="\n\n# заголовок\n\ndef f():\n    return 1\n",
            )
        )
        self.assertEqual(nonempty_line_numbers(submission.text), (2, 4))
        self.assertEqual(nonempty_line_numbers(submission.code), (3, 5, 6))

        report = LengthAnalyzer().analyze(submission, self.context)
        self.assertEqual(len(report.findings), 1)
        finding = report.findings[0]
        self.assertEqual(finding.kind, "rubric_feedback")
        self.assertIsNone(finding.score)
        self.assertIn("text=2, code=3", finding.explanation)
        self.assertEqual(
            [(e.field, e.start_line, e.end_line) for e in finding.evidence],
            [("text", 2, 2), ("text", 4, 4), ("code", 3, 3), ("code", 5, 5), ("code", 6, 6)],
        )

    def test_template_analyzer_multiline_multiple_occurrences_and_whitespace_policy(self) -> None:
        template = "a = 1\nb = 2\n"
        self.assertEqual(template_ranges("a = 1\nb = 2\nc = 3\na = 1\nb = 2\n", template), ((1, 2), (4, 5)))
        self.assertEqual(template_ranges("a = 1 \nb = 2\n", template), ())
        self.assertEqual(template_ranges("a = 1\n", "  \n"), ())

        submission = parse_submission(
            sample_raw_submission(
                code=(
                    "# comment\n"
                    "from typing import Iterable\n"
                    "\n"
                    "def solve(values: Iterable[int]) -> int:\n"
                    "    return 0\n"
                )
            )
        )
        report = TemplateAnalyzer().analyze(submission, self.context)
        finding = report.findings[0]
        self.assertEqual(finding.kind, "similarity")
        self.assertIsNone(finding.score)
        self.assertIn("допустимо", finding.explanation.lower())
        self.assertEqual(
            [(e.field, e.start_line, e.end_line) for e in finding.evidence],
            [("code", 2, 4)],
        )

    def test_template_analyzer_rejects_mismatched_assignment(self) -> None:
        submission = parse_submission(sample_raw_submission(assignment_id="assignment-99"))
        with self.assertRaises(AnalysisFailure):
            TemplateAnalyzer().analyze(submission, self.context)


class TestReportBoundaryValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.submission = parse_submission(sample_raw_submission())
        self.context = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        )
        self.valid_report = LengthAnalyzer().analyze(self.submission, self.context)

    def test_reject_out_of_range_and_invalid_evidence(self) -> None:
        bad_evidences = [
            Evidence(self.submission.submission_id, "code", 0, 1),
            Evidence(self.submission.submission_id, "code", 3, 2),
            Evidence(self.submission.submission_id, "code", 1, 99),
            Evidence("other-sub", "code", 1, 1),
            Evidence(self.submission.submission_id, "invalid", 1, 1),  # type: ignore[arg-type]
            Evidence(self.submission.submission_id, "code", True, 1),  # type: ignore[arg-type]
        ]
        for bad_ev in bad_evidences:
            with self.subTest(evidence=bad_ev):
                bad_finding = Finding("rubric_feedback", None, (bad_ev,), "объяснение")
                bad_report = replace(self.valid_report, findings=(bad_finding,))
                with self.assertRaises(AnalysisFailure):
                    validate_report(bad_report, self.submission, self.context)

    def test_reject_invalid_scores_and_metadata(self) -> None:
        for bad_score in (True, False, float("nan"), float("inf"), -0.1, 1.5):
            with self.subTest(score=bad_score):
                bad_finding = Finding("rubric_feedback", bad_score, (), "объяснение")  # type: ignore[arg-type]
                bad_report = replace(self.valid_report, findings=(bad_finding,))
                with self.assertRaises(AnalysisFailure):
                    validate_report(bad_report, self.submission, self.context)

        bad_reports = [
            replace(self.valid_report, submission_hash="tampered"),
            replace(self.valid_report, config_hash="tampered"),
            replace(self.valid_report, created_at="2026-09-01T10:00:00"),
            replace(self.valid_report, review_required="yes"),  # type: ignore[arg-type]
            replace(
                self.valid_report,
                findings=(Finding("rubric_feedback", None, (), "   "),),
            ),
        ]
        for bad_report in bad_reports:
            with self.subTest(report=bad_report):
                with self.assertRaises(AnalysisFailure):
                    validate_report(bad_report, self.submission, self.context)

    def test_config_hash_changes_on_version_or_template_change(self) -> None:
        changed_version = AnalysisContext(self.context.assignment, config_version="2")
        changed_template = AnalysisContext(
            replace(self.context.assignment, allowed_template="import math\n")
        )
        self.assertNotEqual(config_hash(self.context), config_hash(changed_version))
        self.assertNotEqual(config_hash(self.context), config_hash(changed_template))

    def test_make_report_supports_deterministic_id_and_clock(self) -> None:
        fixed_time = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
        report = make_report(
            self.submission,
            self.context,
            "custom",
            "1.0",
            (Finding("rubric_feedback", 0.5, (), "тестовое наблюдение"),),
            id_factory=lambda: "fixed-id",
            clock=lambda: fixed_time,
        )
        self.assertEqual(report.report_id, "fixed-id")
        self.assertEqual(report.created_at, "2026-09-01T12:00:00+00:00")


class TestRegistryServiceAndExtensibility(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemorySubmissionRepository()
        self.submission_service = SubmissionService(self.repo)
        self.submission_service.accept(sample_raw_submission())
        self.registry = build_default_registry()
        self.analysis_service = AnalysisService(self.repo, self.registry)
        self.context = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",)),
            submissions=self.repo,
        )

    def test_registry_guards(self) -> None:
        with self.assertRaises(AnalysisFailure):
            self.registry.register("length", LengthAnalyzer)
        with self.assertRaises(AnalysisFailure):
            self.registry.register("  ", LengthAnalyzer)
        with self.assertRaises(AnalysisFailure):
            self.registry.create("unknown")

        class MismatchedIdAnalyzer:
            analyzer_id = "other"
            analyzer_version = "1.0"

            def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
                return LengthAnalyzer().analyze(submission, context)

        self.registry.register("mismatch", MismatchedIdAnalyzer)
        with self.assertRaises(AnalysisFailure):
            self.registry.create("mismatch")

    def test_broken_and_crashing_analyzers_do_not_corrupt_stored_submission(self) -> None:
        before = self.repo.get("sub-001")

        class TamperedReportAnalyzer:
            analyzer_id = "tampered"
            analyzer_version = "1.0"

            def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
                good = LengthAnalyzer().analyze(submission, context)
                return replace(good, analyzer_id="tampered", submission_hash="bad-hash")

        class CrashingAnalyzer:
            analyzer_id = "crashing"
            analyzer_version = "1.0"

            def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
                raise ZeroDivisionError("unexpected internal failure")

        self.registry.register("tampered", TamperedReportAnalyzer)
        self.registry.register("crashing", CrashingAnalyzer)

        with self.assertRaises(AnalysisFailure):
            self.analysis_service.run("sub-001", "tampered", self.context)

        with self.assertLogs("school_lab.services", level="ERROR") as logs:
            with self.assertRaises(AnalysisFailure) as crash_ctx:
                self.analysis_service.run("sub-001", "crashing", self.context)
        self.assertIsInstance(crash_ctx.exception.__cause__, ZeroDivisionError)
        self.assertTrue(any("unexpected_analyzer_error" in msg for msg in logs.output))
        self.assertEqual(self.repo.get("sub-001"), before)

    def test_third_analyzer_plugs_in_without_changing_analysis_service(self) -> None:
        self.registry.register("ai_declaration", AIDeclarationAnalyzer)

        # 1. used=False
        report_unused = self.analysis_service.run("sub-001", "ai_declaration", self.context)
        self.assertFalse(report_unused.review_required)
        self.assertIn("used=false", report_unused.findings[0].explanation)

        # 2. used=True with valid tool/purpose and verified_by_student=False -> review_required=True
        self.submission_service.accept(
            sample_raw_submission(
                submission_id="sub-ai-unverified",
                ai_declaration={
                    "used": True,
                    "tool": "учебный помощник",
                    "purpose": "разбор тестов",
                    "verified_by_student": False,
                },
            )
        )
        report_unverified = self.analysis_service.run(
            "sub-ai-unverified", "ai_declaration", self.context
        )
        self.assertTrue(report_unverified.review_required)
        self.assertIn("учебный помощник", report_unverified.findings[0].explanation)

        # 3. Direct domain Submission with used=True and empty tool/purpose -> flagged for review
        incomplete = Submission(
            schema_version=1,
            submission_id="sub-ai-empty",
            student_id="student-099",
            assignment_id="assignment-01",
            submitted_at="2026-09-01T10:15:00+03:00",
            text="Пояснение",
            code="def solve(x):\n    return 0\n",
            template_id=None,
            ai_declaration=AIDeclaration(
                used=True,
                tool="",
                purpose=None,
                verified_by_student=True,
            ),
        )
        self.repo.add(incomplete)
        report_empty = self.analysis_service.run("sub-ai-empty", "ai_declaration", self.context)
        self.assertTrue(report_empty.review_required)
        self.assertIn("tool", report_empty.findings[0].explanation)

    def test_end_to_end_cli_analyze_and_logging_redaction(self) -> None:
        log_buf = io.StringIO()
        svc_logger = logging.getLogger("school_lab.services")
        handler = logging.StreamHandler(log_buf)
        svc_logger.addHandler(handler)
        svc_logger.setLevel(logging.INFO)
        try:
            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                exit_code = cli_main(
                    [
                        "analyze",
                        str(DATA_DIR / "submissions.jsonl"),
                        "--assignments",
                        str(DATA_DIR / "assignments.json"),
                        "--analyzer",
                        "all",
                    ]
                )
        finally:
            svc_logger.removeHandler(handler)
            handler.close()

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr_buf.getvalue(), "")
        payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(len(payload["import"]["accepted"]), 12)
        self.assertEqual(len(payload["reports"]), 24)
        self.assertEqual(payload["analysis_errors"], [])
        self.assertNotIn("def solve(", log_buf.getvalue())

    def test_end_to_end_python_api_corpus(self) -> None:
        assignments = load_assignments(DATA_DIR / "assignments.json")
        repo = InMemorySubmissionRepository()
        sub_svc = SubmissionService(repo)
        summary = import_source(JSONLSource(DATA_DIR / "submissions.jsonl"), sub_svc)
        self.assertEqual(len(summary.accepted), 12)
        self.assertEqual(summary.errors, [])

        analysis_svc = AnalysisService(repo, build_default_registry())
        ctx = AnalysisContext(assignment=assignments["assignment-01"], submissions=repo)
        for sub_id in summary.accepted:
            stored = repo.get(sub_id)
            assert stored is not None
            for name in ("length", "template"):
                report = analysis_svc.run(sub_id, name, ctx)
                validate_report(report, stored, ctx)
                self.assertEqual(repo.get(sub_id), stored)


if __name__ == "__main__":
    unittest.main()
