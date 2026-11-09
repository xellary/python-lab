from __future__ import annotations

import copy
from dataclasses import FrozenInstanceError, asdict, replace
import unittest

from school_lab.errors import SubmissionError
from school_lab.hashing import submission_hash
from school_lab.parsing import decode_json, load_assignments, parse_submission
from tests.helpers import DATA_DIR, sample_raw_submission


class TestJsonDecoding(unittest.TestCase):
    def test_decode_valid_json(self) -> None:
        raw = decode_json('{"a": 1, "b": "ok"}')
        self.assertEqual(raw, {"a": 1, "b": "ok"})

    def test_reject_broken_json_syntax(self) -> None:
        with self.assertRaises(SubmissionError) as ctx:
            decode_json("{broken")
        self.assertEqual(ctx.exception.code, "invalid_json")
        self.assertEqual(ctx.exception.field, "json")

    def test_reject_empty_line(self) -> None:
        with self.assertRaises(SubmissionError) as ctx:
            decode_json("   \n")
        self.assertEqual(ctx.exception.code, "invalid_json")

    def test_reject_repeated_keys(self) -> None:
        with self.assertRaises(SubmissionError) as ctx:
            decode_json('{"student_id": "a", "student_id": "b"}')
        self.assertEqual(ctx.exception.code, "invalid_json")
        self.assertEqual(ctx.exception.field, "student_id")

    def test_reject_nan_and_infinity(self) -> None:
        for payload in ('{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}'):
            with self.subTest(payload=payload):
                with self.assertRaises(SubmissionError) as ctx:
                    decode_json(payload)
                self.assertEqual(ctx.exception.code, "invalid_json")


class TestSubmissionParsing(unittest.TestCase):
    def test_parse_valid_preserves_exact_content_and_does_not_mutate_input(self) -> None:
        raw = sample_raw_submission()
        snapshot = copy.deepcopy(raw)
        submission = parse_submission(raw)

        self.assertEqual(raw, snapshot)
        self.assertEqual(asdict(submission), snapshot)
        self.assertEqual(submission.code, raw["code"])
        self.assertEqual(submission.submitted_at, raw["submitted_at"])

    def test_submission_and_declaration_are_frozen(self) -> None:
        submission = parse_submission(sample_raw_submission())
        with self.assertRaises(FrozenInstanceError):
            submission.student_id = "other"  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            submission.ai_declaration.used = True  # type: ignore[misc]

    def test_valid_submission_with_utc_z_suffix_and_ai_used(self) -> None:
        raw = sample_raw_submission(
            submitted_at="2026-09-01T07:01:00Z",
            template_id=None,
            ai_declaration={
                "used": True,
                "tool": "учебный помощник",
                "purpose": "обсуждение краевых случаев",
                "verified_by_student": False,
            },
        )
        submission = parse_submission(raw)
        self.assertTrue(submission.ai_declaration.used)
        self.assertIsNone(submission.template_id)

    def test_invalid_cases_raise_expected_error_without_mutating_input(self) -> None:
        missing_nested = sample_raw_submission()
        del missing_nested["ai_declaration"]["purpose"]  # type: ignore[index]

        extra_nested = sample_raw_submission()
        extra_nested["ai_declaration"]["extra"] = 1  # type: ignore[index]

        missing_outer = sample_raw_submission()
        del missing_outer["student_id"]

        cases: list[tuple[str, object, str, str]] = [
            ("non_dict_list", [1, 2, 3], "schema_error", "submission"),
            ("bool_version", sample_raw_submission(schema_version=True), "schema_error", "schema_version"),
            ("unsupported_version", sample_raw_submission(schema_version=2), "unsupported_version", "schema_version"),
            ("missing_outer", missing_outer, "schema_error", "student_id"),
            ("unknown_outer", sample_raw_submission(unknown="value"), "schema_error", "unknown"),
            ("empty_student_id", sample_raw_submission(student_id="  "), "schema_error", "student_id"),
            ("none_student_id", sample_raw_submission(student_id=None), "schema_error", "student_id"),
            ("int_student_id", sample_raw_submission(student_id=42), "schema_error", "student_id"),
            ("naive_timestamp", sample_raw_submission(submitted_at="2026-09-01T10:00:00"), "schema_error", "submitted_at"),
            ("bad_timestamp", sample_raw_submission(submitted_at="not-a-date"), "schema_error", "submitted_at"),
            ("int_code", sample_raw_submission(code=123), "schema_error", "code"),
            ("both_empty", sample_raw_submission(text=" ", code="\n\t"), "schema_error", "text/code"),
            ("blank_template_id", sample_raw_submission(template_id=" "), "schema_error", "template_id"),
            ("missing_nested_field", missing_nested, "schema_error", "ai_declaration.purpose"),
            ("extra_nested_field", extra_nested, "schema_error", "ai_declaration.extra"),
            (
                "string_false_bool",
                sample_raw_submission(
                    ai_declaration={
                        "used": "false",
                        "tool": None,
                        "purpose": None,
                        "verified_by_student": True,
                    }
                ),
                "schema_error",
                "ai_declaration.used",
            ),
            (
                "used_without_tool_and_purpose",
                sample_raw_submission(
                    ai_declaration={
                        "used": True,
                        "tool": None,
                        "purpose": None,
                        "verified_by_student": False,
                    }
                ),
                "schema_error",
                "ai_declaration",
            ),
        ]

        for label, payload, expected_code, expected_field in cases:
            with self.subTest(case=label):
                before = copy.deepcopy(payload)
                with self.assertRaises(SubmissionError) as ctx:
                    parse_submission(payload)
                self.assertEqual(ctx.exception.code, expected_code)
                self.assertEqual(ctx.exception.field, expected_field)
                self.assertEqual(payload, before)


class TestHashingAndAssignments(unittest.TestCase):
    def test_submission_hash_stability_and_sensitivity(self) -> None:
        raw = sample_raw_submission()
        reordered = dict(reversed(list(raw.items())))
        first = parse_submission(raw)
        second = parse_submission(reordered)

        self.assertEqual(submission_hash(first), submission_hash(second))
        self.assertNotEqual(
            submission_hash(first),
            submission_hash(replace(first, code=first.code + "\n")),
        )
        self.assertNotEqual(
            submission_hash(first),
            submission_hash(replace(first, student_id="student-other")),
        )

    def test_load_assignments_file(self) -> None:
        assignments = load_assignments(DATA_DIR / "assignments.json")
        self.assertIn("assignment-01", assignments)
        self.assertEqual(
            assignments["assignment-01"].allowed_template,
            "from typing import Iterable\n",
        )


if __name__ == "__main__":
    unittest.main()
