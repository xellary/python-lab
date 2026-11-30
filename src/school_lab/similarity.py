from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import heapq
from typing import Literal, TypeVar

from school_lab.analyzers import make_report
from school_lab.errors import AnalysisFailure
from school_lab.features import SubmissionFeatures
from school_lab.models import AnalysisContext, AnalysisReport, Evidence, Finding, Submission

T = TypeVar("T")
SimilarityMethod = Literal["token", "ast"]
SimilarityStatus = Literal["ok", "insufficient_data", "syntax_error", "fallback_token"]


@dataclass(frozen=True, slots=True)
class SimilarityPair:
    left_id: str
    right_id: str
    assignment_id: str
    method: SimilarityMethod
    score: float | None
    status: SimilarityStatus
    review_required: bool
    evidence_left: tuple[Evidence, ...]
    evidence_right: tuple[Evidence, ...]
    template_left: tuple[tuple[int, int], ...]
    template_right: tuple[tuple[int, int], ...]
    explanation: str


def jaccard_similarity(left: frozenset[T], right: frozenset[T]) -> float | None:
    len_left = len(left)
    len_right = len(right)
    if len_left == 0 and len_right == 0:
        return None
    if len_left == 0 or len_right == 0:
        return 0.0
    inter = len(left & right)
    return inter / (len_left + len_right - inter)


def _merge_line_spans(spans: Iterable[tuple[int, int]], max_items: int = 5) -> tuple[tuple[int, int], ...]:
    ordered = sorted(set(spans))
    if not ordered:
        return ()
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged[:max_items])


def _build_evidence(
    submission_id: str,
    shared_grams: Iterable[T],
    line_map: Mapping[T, tuple[int, int]],
) -> tuple[Evidence, ...]:
    spans = [line_map[gram] for gram in shared_grams if gram in line_map]
    merged = _merge_line_spans(spans)
    return tuple(
        Evidence(submission_id=submission_id, field="code", start_line=start, end_line=end)
        for start, end in merged
    )


def _template_note(
    template_left: tuple[tuple[int, int], ...],
    template_right: tuple[tuple[int, int], ...],
) -> str:
    if template_left or template_right:
        return (
            f" Строки разрешённого шаблона учтены отдельно "
            f"(совпадений шаблона: left={len(template_left)}, right={len(template_right)})."
        )
    return ""


def compare_features(
    left: SubmissionFeatures,
    right: SubmissionFeatures,
    *,
    method: SimilarityMethod = "token",
    threshold: float = 0.5,
    ast_fallback_to_token: bool = False,
) -> SimilarityPair:
    if left.submission.assignment_id != right.submission.assignment_id:
        raise AnalysisFailure(
            f"Нельзя сравнивать работы разных заданий: "
            f"{left.submission.assignment_id} != {right.submission.assignment_id}"
        )

    t_left = left.token.template_ranges
    t_right = right.token.template_ranges
    t_note = _template_note(t_left, t_right)

    if method == "ast":
        syntax_errors = [
            f"{side.submission.submission_id}: {side.ast.syntax_error}"
            for side in (left, right)
            if side.ast.syntax_error is not None
        ]
        if syntax_errors:
            err_text = "; ".join(syntax_errors)
            if not ast_fallback_to_token:
                return SimilarityPair(
                    left_id=left.submission.submission_id,
                    right_id=right.submission.submission_id,
                    assignment_id=left.submission.assignment_id,
                    method="ast",
                    score=None,
                    status="syntax_error",
                    review_required=False,
                    evidence_left=(),
                    evidence_right=(),
                    template_left=t_left,
                    template_right=t_right,
                    explanation=(
                        f"AST-анализ невозможен из-за синтаксической ошибки ({err_text})."
                        f"{t_note}"
                    ),
                )
            fallback = compare_features(
                left,
                right,
                method="token",
                threshold=threshold,
                ast_fallback_to_token=False,
            )
            return SimilarityPair(
                left_id=fallback.left_id,
                right_id=fallback.right_id,
                assignment_id=fallback.assignment_id,
                method="ast",
                score=fallback.score,
                status="fallback_token",
                review_required=fallback.review_required,
                evidence_left=fallback.evidence_left,
                evidence_right=fallback.evidence_right,
                template_left=t_left,
                template_right=t_right,
                explanation=(
                    f"Использован token baseline fallback из-за синтаксической ошибки "
                    f"({err_text}). {fallback.explanation}"
                ),
            )

        left_set = left.ast.ngrams
        right_set = right.ast.ngrams
        score = jaccard_similarity(left_set, right_set)
        if score is None:
            return SimilarityPair(
                left_id=left.submission.submission_id,
                right_id=right.submission.submission_id,
                assignment_id=left.submission.assignment_id,
                method="ast",
                score=None,
                status="insufficient_data",
                review_required=False,
                evidence_left=(),
                evidence_right=(),
                template_left=t_left,
                template_right=t_right,
                explanation=(
                    "Недостаточно нешаблонных AST-признаков для сравнения (score=null)."
                    f"{t_note}"
                ),
            )
        shared = left_set & right_set
        ev_left = _build_evidence(left.submission.submission_id, shared, left.ast.ngram_lines)
        ev_right = _build_evidence(right.submission.submission_id, shared, right.ast.ngram_lines)
        review = score >= threshold
        explanation = (
            f"AST Jaccard={score:.4f} (совпавших 3-грамм: {len(shared)}). "
            f"Сигнал ручного разбора review_required={review} при пороге {threshold:.2f}; "
            "оценка сходства не является вердиктом о нарушении."
            f"{t_note}"
        )
        return SimilarityPair(
            left_id=left.submission.submission_id,
            right_id=right.submission.submission_id,
            assignment_id=left.submission.assignment_id,
            method="ast",
            score=score,
            status="ok",
            review_required=review,
            evidence_left=ev_left,
            evidence_right=ev_right,
            template_left=t_left,
            template_right=t_right,
            explanation=explanation,
        )

    # method == "token"
    left_set_tok = left.token.ngrams
    right_set_tok = right.token.ngrams
    score = jaccard_similarity(left_set_tok, right_set_tok)
    if score is None:
        return SimilarityPair(
            left_id=left.submission.submission_id,
            right_id=right.submission.submission_id,
            assignment_id=left.submission.assignment_id,
            method="token",
            score=None,
            status="insufficient_data",
            review_required=False,
            evidence_left=(),
            evidence_right=(),
            template_left=t_left,
            template_right=t_right,
            explanation=(
                "Недостаточно нешаблонных токенных 3-грамм для сравнения (score=null)."
                f"{t_note}"
            ),
        )
    shared_tok = left_set_tok & right_set_tok
    ev_left = _build_evidence(left.submission.submission_id, shared_tok, left.token.ngram_lines)
    ev_right = _build_evidence(right.submission.submission_id, shared_tok, right.token.ngram_lines)
    review = score >= threshold
    explanation = (
        f"Token Jaccard={score:.4f} (совпавших 3-грамм: {len(shared_tok)}). "
        f"Сигнал ручного разбора review_required={review} при пороге {threshold:.2f}; "
        "оценка сходства не является вердиктом о нарушении."
        f"{t_note}"
    )
    return SimilarityPair(
        left_id=left.submission.submission_id,
        right_id=right.submission.submission_id,
        assignment_id=left.submission.assignment_id,
        method="token",
        score=score,
        status="ok",
        review_required=review,
        evidence_left=ev_left,
        evidence_right=ev_right,
        template_left=t_left,
        template_right=t_right,
        explanation=explanation,
    )


class SimilarityIndex:
    def __init__(self) -> None:
        self._by_id: dict[str, SubmissionFeatures] = {}
        self._by_assignment: dict[str, list[str]] = {}
        self._by_student_assignment: dict[tuple[str, str], list[str]] = {}

    @classmethod
    def from_stream(cls, stream: Iterable[SubmissionFeatures]) -> SimilarityIndex:
        index = cls()
        for item in stream:
            index.add(item)
        return index

    def add(self, features: SubmissionFeatures) -> None:
        sid = features.submission.submission_id
        if sid in self._by_id:
            return
        self._by_id[sid] = features
        aid = features.submission.assignment_id
        self._by_assignment.setdefault(aid, []).append(sid)
        key = (features.submission.student_id, aid)
        self._by_student_assignment.setdefault(key, []).append(sid)

    def get(self, submission_id: str) -> SubmissionFeatures | None:
        return self._by_id.get(submission_id)

    def __len__(self) -> int:
        return len(self._by_id)

    def same_student_versions(self, submission_id: str) -> tuple[str, ...]:
        item = self._by_id.get(submission_id)
        if item is None:
            raise AnalysisFailure(f"Сдача {submission_id!r} отсутствует в индексе")
        key = (item.submission.student_id, item.submission.assignment_id)
        return tuple(sid for sid in self._by_student_assignment.get(key, ()) if sid != submission_id)

    def compare_pair(
        self,
        left_id: str,
        right_id: str,
        *,
        method: SimilarityMethod = "token",
        threshold: float = 0.5,
        ast_fallback_to_token: bool = False,
    ) -> SimilarityPair:
        if left_id == right_id:
            raise AnalysisFailure("Сравнение сдачи самой с собой (self-match) запрещено")
        left = self._by_id.get(left_id)
        right = self._by_id.get(right_id)
        if left is None or right is None:
            raise AnalysisFailure(f"Сдача не найдена в индексе: {left_id!r}, {right_id!r}")
        return compare_features(
            left,
            right,
            method=method,
            threshold=threshold,
            ast_fallback_to_token=ast_fallback_to_token,
        )

    def _fast_score(
        self,
        left: SubmissionFeatures,
        right: SubmissionFeatures,
        *,
        method: SimilarityMethod,
        ast_fallback_to_token: bool,
    ) -> float | None:
        if method == "ast":
            if left.ast.syntax_error is not None or right.ast.syntax_error is not None:
                if not ast_fallback_to_token:
                    return None
                return jaccard_similarity(left.token.ngrams, right.token.ngrams)
            return jaccard_similarity(left.ast.ngrams, right.ast.ngrams)
        return jaccard_similarity(left.token.ngrams, right.token.ngrams)

    def top_k(
        self,
        submission_id: str,
        *,
        method: SimilarityMethod = "token",
        k: int = 5,
        threshold: float = 0.5,
        ast_fallback_to_token: bool = False,
    ) -> list[SimilarityPair]:
        if k < 0:
            raise ValueError("k must be >= 0")
        target = self._by_id.get(submission_id)
        if target is None:
            raise AnalysisFailure(f"Сдача {submission_id!r} отсутствует в индексе")
        if k == 0:
            return []

        aid = target.submission.assignment_id
        target_student = target.submission.student_id
        scored_candidates: list[tuple[bool, float, str]] = []
        for other_id in self._by_assignment.get(aid, ()):
            if other_id == submission_id:
                continue
            other = self._by_id[other_id]
            if other.submission.student_id == target_student:
                continue
            score = self._fast_score(
                target,
                other,
                method=method,
                ast_fallback_to_token=ast_fallback_to_token,
            )
            scored_candidates.append(
                (score is not None, score if score is not None else -1.0, other_id)
            )

        best_keys = heapq.nlargest(k, scored_candidates)
        return [
            compare_features(
                target,
                self._by_id[other_id],
                method=method,
                threshold=threshold,
                ast_fallback_to_token=ast_fallback_to_token,
            )
            for _, _, other_id in best_keys
        ]

    def all_cross_student_pairs(
        self,
        assignment_id: str,
        *,
        method: SimilarityMethod = "token",
        threshold: float = 0.5,
        ast_fallback_to_token: bool = False,
    ) -> list[SimilarityPair]:
        ids = self._by_assignment.get(assignment_id, [])
        pairs: list[SimilarityPair] = []
        for i, left_id in enumerate(ids):
            left = self._by_id[left_id]
            for right_id in ids[i + 1 :]:
                right = self._by_id[right_id]
                if left.submission.student_id == right.submission.student_id:
                    continue
                pairs.append(
                    compare_features(
                        left,
                        right,
                        method=method,
                        threshold=threshold,
                        ast_fallback_to_token=ast_fallback_to_token,
                    )
                )
        return pairs


class SimilarityAnalyzer:
    def __init__(
        self,
        index: SimilarityIndex,
        *,
        method: SimilarityMethod = "token",
        threshold: float = 0.5,
        top_k: int = 3,
        ast_fallback_to_token: bool = False,
    ) -> None:
        self._index = index
        self._method: SimilarityMethod = method
        self._threshold = threshold
        self._top_k = top_k
        self._ast_fallback_to_token = ast_fallback_to_token
        self.analyzer_id = f"similarity_{method}"
        self.analyzer_version = "2.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        if submission.assignment_id != context.assignment.assignment_id:
            raise AnalysisFailure("Контекст относится к другому заданию")
        candidates = self._index.top_k(
            submission.submission_id,
            method=self._method,
            k=self._top_k,
            threshold=self._threshold,
            ast_fallback_to_token=self._ast_fallback_to_token,
        )
        if not candidates:
            finding = Finding(
                kind="similarity",
                score=None,
                evidence=(),
                explanation="Кандидаты других студентов по данному заданию отсутствуют.",
            )
            return make_report(
                submission,
                context,
                self.analyzer_id,
                self.analyzer_version,
                (finding,),
                review_required=False,
            )

        best = candidates[0]
        finding = Finding(
            kind="similarity",
            score=best.score,
            evidence=best.evidence_left,
            explanation=(
                f"Лучший кандидат: {best.right_id}. {best.explanation}"
            ),
        )
        return make_report(
            submission,
            context,
            self.analyzer_id,
            self.analyzer_version,
            (finding,),
            review_required=best.review_required,
        )
