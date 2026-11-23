from __future__ import annotations

from dataclasses import replace
import json
import unittest

from school_lab.analyzers import AnalyzerRegistry, validate_report
from school_lab.errors import AnalysisFailure
from school_lab.features import (
    extract_ast_features,
    extract_submission_features,
    extract_token_features,
    stream_submission_features,
)
from school_lab.hashing import config_hash
from school_lab.models import AnalysisContext, Assignment
from school_lab.parsing import load_assignments, parse_submission
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import AnalysisService, SubmissionService, import_source
from school_lab.similarity import SimilarityAnalyzer, SimilarityIndex, compare_features
from school_lab.sources import JSONLSource
from tests.helpers import DATA_DIR, sample_raw_submission


class TestCorpusIntegrity(unittest.TestCase):
    def test_corpus_size_labels_and_zero_family_leakage(self) -> None:
        source = JSONLSource(DATA_DIR / "corpus_submissions.jsonl")
        repo = InMemorySubmissionRepository()
        summary = import_source(source, SubmissionService(repo))
        self.assertEqual(summary.errors, [])
        self.assertGreaterEqual(len(summary.accepted), 30)

        metadata = json.loads((DATA_DIR / "corpus_metadata.json").read_text(encoding="utf-8"))
        pairs = json.loads((DATA_DIR / "labeled_pairs.json").read_text(encoding="utf-8"))

        self.assertEqual(set(metadata.keys()), set(summary.accepted))
        self.assertGreaterEqual(len(pairs), 40)
        template_only_pairs = [p for p in pairs if p["template_only"]]
        self.assertGreaterEqual(len(template_only_pairs), 5)

        tuning_families = {m["family_id"] for m in metadata.values() if m["split"] == "tuning"}
        eval_families = {m["family_id"] for m in metadata.values() if m["split"] == "evaluation"}
        self.assertTrue(tuning_families)
        self.assertTrue(eval_families)
        self.assertEqual(tuning_families & eval_families, set())

        for pair in pairs:
            left_meta = metadata[pair["left_id"]]
            right_meta = metadata[pair["right_id"]]
            self.assertEqual(left_meta["split"], pair["split"])
            self.assertEqual(right_meta["split"], pair["split"])
            left_sub = repo.get(pair["left_id"])
            right_sub = repo.get(pair["right_id"])
            assert left_sub is not None and right_sub is not None
            self.assertNotEqual(left_sub.student_id, right_sub.student_id)
            self.assertEqual(left_sub.assignment_id, right_sub.assignment_id)


class TestStreamingFeaturesAndSimilarity(unittest.TestCase):
    def setUp(self) -> None:
        self.assignments = load_assignments(DATA_DIR / "assignments.json")
        self.source = JSONLSource(DATA_DIR / "corpus_submissions.jsonl")
        self.index = SimilarityIndex.from_stream(
            stream_submission_features(self.source, self.assignments)
        )

    def test_streaming_pipeline_is_lazy_generator(self) -> None:
        stream = stream_submission_features(self.source, self.assignments)
        first = next(stream)
        self.assertEqual(first.submission.submission_id, "c-001")
        stream.close()

    def test_exact_copy_and_reformatted_reach_max_similarity(self) -> None:
        for method in ("token", "ast"):
            with self.subTest(method=method):
                exact = self.index.compare_pair("c-001", "c-002", method=method)
                self.assertEqual(exact.status, "ok")
                self.assertEqual(exact.score, 1.0)
                self.assertTrue(exact.evidence_left)
                self.assertTrue(exact.evidence_right)

                reformatted = self.index.compare_pair("c-001", "c-003", method=method)
                self.assertEqual(reformatted.status, "ok")
                self.assertEqual(reformatted.score, 1.0)

    def test_renamed_variables_captured_by_ast_better_than_token(self) -> None:
        token_pair = self.index.compare_pair("c-006", "c-007", method="token")
        ast_pair = self.index.compare_pair("c-006", "c-007", method="ast")

        assert token_pair.score is not None and ast_pair.score is not None
        self.assertEqual(ast_pair.score, 1.0)
        self.assertLess(token_pair.score, ast_pair.score)

    def test_independent_solutions_have_low_similarity(self) -> None:
        for method in ("token", "ast"):
            with self.subTest(method=method):
                pair = self.index.compare_pair("c-001", "c-006", method=method)
                assert pair.score is not None
                self.assertLess(pair.score, 0.4)

    def test_allowed_template_only_does_not_create_false_accusation(self) -> None:
        for method in ("token", "ast"):
            with self.subTest(method=method):
                pair = self.index.compare_pair("c-011", "c-012", method=method)
                self.assertIsNone(pair.score)
                self.assertEqual(pair.status, "insufficient_data")
                self.assertFalse(pair.review_required)
                self.assertTrue(pair.template_left)
                self.assertTrue(pair.template_right)

    def test_empty_code_and_syntax_error_handling(self) -> None:
        empty_pair = self.index.compare_pair("c-001", "c-015", method="token")
        self.assertEqual(empty_pair.status, "ok")
        self.assertEqual(empty_pair.score, 0.0)

        two_empty_left = extract_submission_features(
            parse_submission(sample_raw_submission(submission_id="e1", code="# comment only\n"))
        )
        two_empty_right = extract_submission_features(
            parse_submission(sample_raw_submission(submission_id="e2", student_id="student-002", code="# another\n"))
        )
        both_empty = compare_features(two_empty_left, two_empty_right, method="token")
        self.assertIsNone(both_empty.score)
        self.assertEqual(both_empty.status, "insufficient_data")

        ast_err = self.index.compare_pair("c-001", "c-014", method="ast", ast_fallback_to_token=False)
        self.assertIsNone(ast_err.score)
        self.assertEqual(ast_err.status, "syntax_error")
        self.assertIn("SyntaxError", ast_err.explanation)

        ast_fallback = self.index.compare_pair("c-001", "c-014", method="ast", ast_fallback_to_token=True)
        self.assertEqual(ast_fallback.status, "fallback_token")
        self.assertIsNotNone(ast_fallback.score)
        self.assertIn("fallback", ast_fallback.explanation.lower())

    def test_self_match_same_student_and_other_assignment_rules(self) -> None:
        with self.assertRaises(AnalysisFailure):
            self.index.compare_pair("c-001", "c-001", method="token")

        with self.assertRaises(AnalysisFailure):
            self.index.compare_pair("c-001", "c-016", method="token")

        self.assertEqual(self.index.same_student_versions("c-001"), ("c-005",))

        top_candidates = self.index.top_k("c-001", method="token", k=10)
        candidate_ids = {pair.right_id for pair in top_candidates}
        self.assertNotIn("c-001", candidate_ids)
        self.assertNotIn("c-005", candidate_ids)
        self.assertTrue(all(pair.assignment_id == "assignment-01" for pair in top_candidates))
        self.assertEqual(top_candidates[0].score, 1.0)

    def test_evidence_line_ranges_always_within_original_source_lines(self) -> None:
        for method in ("token", "ast"):
            for pair in self.index.all_cross_student_pairs("assignment-01", method=method):
                left_lines = len(self.index.get(pair.left_id).submission.code.splitlines())  # type: ignore[union-attr]
                right_lines = len(self.index.get(pair.right_id).submission.code.splitlines())  # type: ignore[union-attr]
                for ev in pair.evidence_left:
                    self.assertEqual(ev.submission_id, pair.left_id)
                    self.assertTrue(1 <= ev.start_line <= ev.end_line <= left_lines)
                for ev in pair.evidence_right:
                    self.assertEqual(ev.submission_id, pair.right_id)
                    self.assertTrue(1 <= ev.start_line <= ev.end_line <= right_lines)

    def test_new_template_changes_config_hash_and_analysis_report(self) -> None:
        repo = InMemorySubmissionRepository()
        import_source(self.source, SubmissionService(repo))
        base_assignment = self.assignments["assignment-01"]
        expanded_template = (
            "from typing import Iterable\n\n"
            "def solve(values: Iterable[int]) -> int:\n"
            "    return 0\n"
        )
        updated_assignment = replace(base_assignment, allowed_template=expanded_template)

        ctx_before = AnalysisContext(assignment=base_assignment, config_version="1")
        ctx_after = AnalysisContext(assignment=updated_assignment, config_version="2")
        self.assertNotEqual(config_hash(ctx_before), config_hash(ctx_after))

        idx_before = SimilarityIndex.from_stream(
            stream_submission_features(self.source, {"assignment-01": base_assignment})
        )
        idx_after = SimilarityIndex.from_stream(
            stream_submission_features(self.source, {"assignment-01": updated_assignment})
        )

        reg_before = AnalyzerRegistry()
        reg_before.register("similarity_token", lambda: SimilarityAnalyzer(idx_before, method="token"))
        rep_before = AnalysisService(repo, reg_before).run("c-013", "similarity_token", ctx_before)

        reg_after = AnalyzerRegistry()
        reg_after.register("similarity_token", lambda: SimilarityAnalyzer(idx_after, method="token"))
        rep_after = AnalysisService(repo, reg_after).run("c-013", "similarity_token", ctx_after)

        sub_c013 = repo.get("c-013")
        assert sub_c013 is not None
        validate_report(rep_before, sub_c013, ctx_before)
        validate_report(rep_after, sub_c013, ctx_after)
        self.assertNotEqual(rep_before.config_hash, rep_after.config_hash)
        # Before adding stub to template, c-013 has non-template tokens; after adding full stub to template, none remain.
        self.assertTrue(extract_token_features(sub_c013, base_assignment.allowed_template).ngrams)
        self.assertFalse(extract_token_features(sub_c013, expanded_template).ngrams)
        self.assertFalse(extract_ast_features(sub_c013, expanded_template).ngrams)


if __name__ == "__main__":
    unittest.main()
