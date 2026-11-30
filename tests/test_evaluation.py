from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest

from school_lab.cli import main as cli_main
from school_lab.evaluation import (
    LabeledPair,
    check_family_leakage,
    evaluate_method,
    load_labeled_pairs,
    select_threshold,
)
from school_lab.features import stream_submission_features
from school_lab.parsing import load_assignments
from school_lab.similarity import SimilarityIndex, compare_features
from school_lab.sources import JSONLSource
from tests.helpers import DATA_DIR


class TestEvaluationAndOptimizationEquivalence(unittest.TestCase):
    def setUp(self) -> None:
        self.assignments = load_assignments(DATA_DIR / "assignments.json")
        self.metadata = json.loads((DATA_DIR / "corpus_metadata.json").read_text(encoding="utf-8"))
        self.pairs = load_labeled_pairs(DATA_DIR / "labeled_pairs.json")
        self.index = SimilarityIndex.from_stream(
            stream_submission_features(JSONLSource(DATA_DIR / "corpus_submissions.jsonl"), self.assignments)
        )

    def test_zero_family_leakage_and_detector_catches_leakage(self) -> None:
        self.assertEqual(check_family_leakage(self.metadata, self.pairs), [])

        leaked_meta = dict(self.metadata)
        leaked_meta["c-019"] = {**leaked_meta["c-019"], "family_id": "fam-t1"}
        self.assertIn("fam-t1", check_family_leakage(leaked_meta, self.pairs))

        bad_pair = LabeledPair("c-001", "c-019", "assignment-01", "tuning", False, False, "independent")
        leaks = check_family_leakage(self.metadata, [bad_pair])
        self.assertTrue(any("pair_split_mismatch" in item for item in leaks))

    def test_tuning_and_evaluation_metrics_for_token_and_ast(self) -> None:
        tuning = [p for p in self.pairs if p.split == "tuning"]
        evaluation = [p for p in self.pairs if p.split == "evaluation"]

        tok_thr = select_threshold(self.index, tuning, method="token")
        ast_thr = select_threshold(self.index, tuning, method="ast")

        tok_res = evaluate_method(self.index, evaluation, method="token", threshold=tok_thr)
        ast_res = evaluate_method(self.index, evaluation, method="ast", threshold=ast_thr)

        self.assertEqual(tok_res.total_pairs, 24)
        self.assertEqual(ast_res.total_pairs, 24)
        self.assertGreater(tok_res.undefined_rate, 0.0)
        self.assertGreater(ast_res.undefined_rate, 0.0)
        self.assertGreaterEqual(ast_res.f1, tok_res.f1)
        # Verify confusion matrix sums + undefined equals total_pairs
        for res in (tok_res, ast_res):
            c = res.confusion
            self.assertEqual(c.tp + c.fp + c.tn + c.fn + res.undefined_count, res.total_pairs)

    def test_optimized_top_k_matches_naive_full_comparison_exactly(self) -> None:
        for method in ("token", "ast"):
            for sid in ("c-001", "c-006", "c-011", "c-019", "c-023", "c-032"):
                with self.subTest(method=method, sid=sid):
                    fast = self.index.top_k(sid, method=method, k=5, threshold=0.2)
                    target = self.index.get(sid)
                    assert target is not None
                    naive = [
                        compare_features(target, other, method=method, threshold=0.2)
                        for other_id in self.metadata
                        if other_id != sid
                        and (other := self.index.get(other_id)) is not None
                        and other.submission.assignment_id == target.submission.assignment_id
                        and other.submission.student_id != target.submission.student_id
                    ]
                    naive.sort(
                        key=lambda pair: (
                            pair.score is not None,
                            pair.score if pair.score is not None else -1.0,
                            pair.right_id,
                        ),
                        reverse=True,
                    )
                    self.assertEqual(fast, naive[:5])

    def test_cli_evaluate_command_returns_valid_json(self) -> None:
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = cli_main(
                [
                    "evaluate",
                    str(DATA_DIR / "corpus_submissions.jsonl"),
                    "--assignments",
                    str(DATA_DIR / "assignments.json"),
                    "--metadata",
                    str(DATA_DIR / "corpus_metadata.json"),
                    "--pairs",
                    str(DATA_DIR / "labeled_pairs.json"),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr_buf.getvalue(), "")
        payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(payload["indexed_submissions"], 36)
        self.assertIn("token", payload["methods"])
        self.assertIn("ast", payload["methods"])


if __name__ == "__main__":
    unittest.main()
