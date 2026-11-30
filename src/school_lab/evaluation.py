from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Literal

from school_lab.errors import AnalysisFailure
from school_lab.similarity import SimilarityIndex, SimilarityMethod

ErrorKind = Literal["false_positive", "false_negative", "undefined"]


@dataclass(frozen=True, slots=True)
class LabeledPair:
    left_id: str
    right_id: str
    assignment_id: str
    split: Literal["tuning", "evaluation"]
    derivation_relation: bool
    template_only: bool
    pair_type: str


@dataclass(frozen=True, slots=True)
class ConfusionMatrix:
    tp: int
    fp: int
    tn: int
    fn: int


@dataclass(frozen=True, slots=True)
class EvaluationErrorCase:
    left_id: str
    right_id: str
    pair_type: str
    template_only: bool
    derivation_relation: bool
    score: float | None
    status: str
    error_kind: ErrorKind
    explanation: str


@dataclass(frozen=True, slots=True)
class MethodEvaluation:
    method: SimilarityMethod
    threshold: float
    confusion: ConfusionMatrix
    precision: float
    recall: float
    f1: float
    total_pairs: int
    undefined_count: int
    undefined_rate: float
    errors: tuple[EvaluationErrorCase, ...]


def load_labeled_pairs(path: Path) -> list[LabeledPair]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise AnalysisFailure("Файл размеченных пар должен содержать JSON-список")
    return [
        LabeledPair(
            left_id=str(item["left_id"]),
            right_id=str(item["right_id"]),
            assignment_id=str(item["assignment_id"]),
            split=item["split"],
            derivation_relation=bool(item["derivation_relation"]),
            template_only=bool(item["template_only"]),
            pair_type=str(item["pair_type"]),
        )
        for item in raw
    ]


def check_family_leakage(
    metadata: Mapping[str, Mapping[str, str]],
    pairs: Sequence[LabeledPair],
) -> list[str]:
    tuning_families: set[str] = set()
    eval_families: set[str] = set()
    for meta in metadata.values():
        if meta["split"] == "tuning":
            tuning_families.add(meta["family_id"])
        elif meta["split"] == "evaluation":
            eval_families.add(meta["family_id"])
    leaked = sorted(tuning_families & eval_families)

    for pair in pairs:
        left_split = metadata[pair.left_id]["split"]
        right_split = metadata[pair.right_id]["split"]
        if left_split != pair.split or right_split != pair.split:
            leaked.append(f"pair_split_mismatch:{pair.left_id}:{pair.right_id}")
    return leaked


def _metrics_from_counts(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return precision, recall, f1


def select_threshold(
    index: SimilarityIndex,
    tuning_pairs: Sequence[LabeledPair],
    *,
    method: SimilarityMethod,
    candidates: Sequence[float] | None = None,
    ast_fallback_to_token: bool = False,
) -> float:
    if not tuning_pairs:
        raise AnalysisFailure("Набор настройки (tuning) не может быть пустым")

    grid = (
        tuple(round(step / 20, 2) for step in range(1, 20))
        if candidates is None
        else tuple(candidates)
    )
    scored: list[tuple[bool, float | None]] = [
        (
            pair.derivation_relation,
            index.compare_pair(
                pair.left_id,
                pair.right_id,
                method=method,
                threshold=0.5,
                ast_fallback_to_token=ast_fallback_to_token,
            ).score,
        )
        for pair in tuning_pairs
    ]

    best_threshold = grid[0]
    best_key = (-1.0, -1.0, -1.0)
    for threshold in grid:
        tp = fp = fn = 0
        for expected, score in scored:
            if score is None:
                continue
            predicted = score >= threshold
            if predicted and expected:
                tp += 1
            elif predicted and not expected:
                fp += 1
            elif not predicted and expected:
                fn += 1
        precision, recall, f1 = _metrics_from_counts(tp, fp, fn)
        key = (round(f1, 6), round(precision, 6), round(recall, 6))
        if key > best_key:
            best_key = key
            best_threshold = threshold
    return best_threshold


def evaluate_method(
    index: SimilarityIndex,
    eval_pairs: Sequence[LabeledPair],
    *,
    method: SimilarityMethod,
    threshold: float,
    ast_fallback_to_token: bool = False,
) -> MethodEvaluation:
    tp = fp = tn = fn = undefined_count = 0
    errors: list[EvaluationErrorCase] = []

    for pair in eval_pairs:
        result = index.compare_pair(
            pair.left_id,
            pair.right_id,
            method=method,
            threshold=threshold,
            ast_fallback_to_token=ast_fallback_to_token,
        )
        if result.score is None:
            undefined_count += 1
            errors.append(
                EvaluationErrorCase(
                    left_id=pair.left_id,
                    right_id=pair.right_id,
                    pair_type=pair.pair_type,
                    template_only=pair.template_only,
                    derivation_relation=pair.derivation_relation,
                    score=None,
                    status=result.status,
                    error_kind="undefined",
                    explanation=result.explanation,
                )
            )
            continue

        predicted = result.review_required
        expected = pair.derivation_relation
        if predicted and expected:
            tp += 1
        elif predicted and not expected:
            fp += 1
            errors.append(
                EvaluationErrorCase(
                    left_id=pair.left_id,
                    right_id=pair.right_id,
                    pair_type=pair.pair_type,
                    template_only=pair.template_only,
                    derivation_relation=expected,
                    score=result.score,
                    status=result.status,
                    error_kind="false_positive",
                    explanation=result.explanation,
                )
            )
        elif not predicted and expected:
            fn += 1
            errors.append(
                EvaluationErrorCase(
                    left_id=pair.left_id,
                    right_id=pair.right_id,
                    pair_type=pair.pair_type,
                    template_only=pair.template_only,
                    derivation_relation=expected,
                    score=result.score,
                    status=result.status,
                    error_kind="false_negative",
                    explanation=result.explanation,
                )
            )
        else:
            tn += 1

    precision, recall, f1 = _metrics_from_counts(tp, fp, fn)
    total = len(eval_pairs)
    undefined_rate = undefined_count / total if total > 0 else 0.0

    return MethodEvaluation(
        method=method,
        threshold=threshold,
        confusion=ConfusionMatrix(tp=tp, fp=fp, tn=tn, fn=fn),
        precision=precision,
        recall=recall,
        f1=f1,
        total_pairs=total,
        undefined_count=undefined_count,
        undefined_rate=undefined_rate,
        errors=tuple(errors),
    )
