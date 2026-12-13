from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from school_lab.analyzers import Analyzer, AnalyzerRegistry, LengthAnalyzer, make_report
from school_lab.cli import main as cli_main
from school_lab.errors import SubmissionError
from school_lab.models import AnalysisContext, Assignment, Finding
from school_lab.parsing import parse_submission
from school_lab.reliability import (
    ReliablePipelineRunner,
    build_student_feedback,
    record_teacher_decision,
)
from school_lab.storage import SQLiteLabStorage
from tests.helpers import DATA_DIR, sample_raw_submission
from tests.test_analyzers import AnalyzerContractMixin


class MaxLineLengthPlugin:
    analyzer_id = "max_line_length"
    analyzer_version = "1.0"

    def __init__(self, limit: int = 100) -> None:
        self._limit = limit

    def analyze(self, submission, context):
        long_lines = [
            idx
            for idx, line in enumerate(submission.code.splitlines(), start=1)
            if len(line) > self._limit
        ]
        explanation = (
            f"Найдены строки длиннее {self._limit} символов: {long_lines}."
            if long_lines
            else f"Все строки кода укладываются в лимит {self._limit} символов."
        )
        return make_report(
            submission,
            context,
            self.analyzer_id,
            self.analyzer_version,
            (Finding("rubric_feedback", None, (), explanation),),
            review_required=bool(long_lines),
        )


class TestCustomPluginContract(AnalyzerContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.submission = parse_submission(sample_raw_submission())
        self.context = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        )

    def make_analyzer(self) -> Analyzer:
        return MaxLineLengthPlugin(limit=80)


class TestTeacherDecisionAndReleaseWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "release.db"
        self.backup_path = Path(self._tmp.name) / "backup.db"
        self.restored_path = Path(self._tmp.name) / "restored.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_analyzer_never_creates_teacher_decision_and_policy_violation_requires_rationale(self) -> None:
        sub = parse_submission(sample_raw_submission(submission_id="sub-001"))
        ctx = AnalysisContext(
            assignment=Assignment("assignment-01", "from typing import Iterable\n", ("req-1",))
        )
        registry = AnalyzerRegistry()
        registry.register("length", LengthAnalyzer)
        registry.register("max_line_length", MaxLineLengthPlugin)

        with SQLiteLabStorage(self.db_path) as storage:
            storage.add(sub)
            runner = ReliablePipelineRunner(storage, registry)
            runner.run(
                [
                    ("sub-001", "length", ctx),
                    ("sub-001", "max_line_length", ctx),
                ]
            )
            reports = storage.list_reports("sub-001")
            self.assertEqual(len(reports), 2)
            # Analyzers must NEVER create TeacherDecision automatically
            self.assertEqual(storage.list_teacher_decisions(), [])

            report_id = reports[0].report_id
            with self.assertRaises(SubmissionError) as err_ctx:
                record_teacher_decision(
                    storage,
                    report_id=report_id,
                    teacher_id="teacher-01",
                    outcome="policy_violation",
                    rationale="   ",
                )
            self.assertEqual(err_ctx.exception.code, "schema_error")
            self.assertEqual(err_ctx.exception.field, "rationale")

            # Two distinct teacher decisions are saved as history without overwriting
            d1 = record_teacher_decision(
                storage,
                report_id=report_id,
                teacher_id="teacher-01",
                outcome="needs_clarification",
                rationale="Уточните выбор алгоритма на очной проверке.",
            )
            d2 = record_teacher_decision(
                storage,
                report_id=report_id,
                teacher_id="teacher-02",
                outcome="no_issue",
                rationale="Пояснение получено, замечаний нет.",
            )
            history = storage.list_teacher_decisions(report_id=report_id)
            self.assertEqual([d.decision_id for d in history], [d1.decision_id, d2.decision_id])
            self.assertEqual([d.outcome for d in history], ["needs_clarification", "no_issue"])

            feedback = build_student_feedback(storage, "sub-001")
            self.assertEqual(feedback["submission_id"], "sub-001")
            self.assertEqual(len(feedback["reviews"]), 2)

    def test_end_to_end_cli_pipeline_decisions_feedback_and_backup_restore(self) -> None:
        def invoke(*args: str) -> tuple[int, str, str]:
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                code = cli_main(list(args))
            return code, out_buf.getvalue(), err_buf.getvalue()

        # 1. Run resilient pipeline on corpus (imports submissions + runs length & template)
        code, out, err = invoke(
            "run-pipeline",
            str(DATA_DIR / "submissions.jsonl"),
            "--db", str(self.db_path),
            "--assignments", str(DATA_DIR / "assignments.json"),
            "--analyzer", "length",
            "--correlation-id", "release-demo-1",
        )
        self.assertEqual(code, 0, err)
        res1 = json.loads(out)
        self.assertEqual(len(res1["processed_jobs"]), 12)
        self.assertEqual(res1["skipped_completed"], [])

        # 2. Re-run pipeline -> all 12 already completed, skipped cleanly
        code, out, err = invoke(
            "run-pipeline",
            "--db", str(self.db_path),
            "--assignments", str(DATA_DIR / "assignments.json"),
            "--analyzer", "length",
            "--correlation-id", "release-demo-2",
        )
        self.assertEqual(code, 0, err)
        res2 = json.loads(out)
        self.assertEqual(len(res2["skipped_completed"]), 12)
        self.assertEqual(res2["processed_jobs"], [])

        # 3. Get report_id for sub-003 (submission with AI declaration used=True)
        code, out, _ = invoke("report", "--db", str(self.db_path), "--submission-id", "sub-003")
        self.assertEqual(code, 0)
        report_id = json.loads(out)["reports"][0]["report_id"]

        # 4. Reject policy_violation with empty rationale
        code, _, err = invoke(
            "decide",
            "--db", str(self.db_path),
            "--report-id", report_id,
            "--teacher-id", "teacher-01",
            "--outcome", "policy_violation",
            "--rationale", "",
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["field"], "rationale")

        # 5. Record two teacher decisions in history
        code, _, _ = invoke(
            "decide",
            "--db", str(self.db_path),
            "--report-id", report_id,
            "--teacher-id", "teacher-01",
            "--outcome", "needs_clarification",
            "--rationale", "Поясните использование генератора.",
        )
        self.assertEqual(code, 0)
        code, _, _ = invoke(
            "decide",
            "--db", str(self.db_path),
            "--report-id", report_id,
            "--teacher-id", "teacher-01",
            "--outcome", "no_issue",
            "--rationale", "Работа проверена, нарушений нет.",
        )
        self.assertEqual(code, 0)

        code, out, _ = invoke("decisions", "--db", str(self.db_path), "--report-id", report_id)
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["decisions"]), 2)

        # 6. Student feedback view & diagnostics
        code, out, _ = invoke("feedback", "--db", str(self.db_path), "--submission-id", "sub-003")
        self.assertEqual(code, 0)
        fb = json.loads(out)
        self.assertTrue(fb["ai_declaration"]["used"])
        self.assertEqual(len(fb["reviews"][0]["teacher_decisions"]), 2)

        code, out, _ = invoke("diagnostics", "--db", str(self.db_path))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["counts_by_status"]["succeeded"], 12)

        # 7. SQLite backup and restore into a brand-new DB file
        code, _, _ = invoke("backup", "--db", str(self.db_path), "--out", str(self.backup_path))
        self.assertEqual(code, 0)
        code, _, _ = invoke("restore", "--backup", str(self.backup_path), "--db", str(self.restored_path))
        self.assertEqual(code, 0)

        code, out, _ = invoke("feedback", "--db", str(self.restored_path), "--submission-id", "sub-003")
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["reviews"][0]["teacher_decisions"]), 2)


if __name__ == "__main__":
    unittest.main()
