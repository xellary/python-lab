from __future__ import annotations

import ast
import builtins
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import io
import tokenize

from school_lab.analyzers import template_ranges
from school_lab.errors import SubmissionError
from school_lab.hashing import submission_hash
from school_lab.models import Assignment, Submission
from school_lab.parsing import parse_submission
from school_lab.sources import SubmissionSource

TokenNGram = tuple[tuple[int, str], ...]
ASTNGram = tuple[str, ...]

_IGNORED_TOKEN_TYPES: frozenset[int] = frozenset(
    {
        tokenize.COMMENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        getattr(tokenize, "TYPE_COMMENT", -1),
    }
)

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins)) | frozenset(
    {
        "Iterable",
        "Sequence",
        "Mapping",
        "Iterator",
        "Callable",
        "Literal",
        "Protocol",
        "Optional",
        "Any",
        "reduce",
        "typing",
        "functools",
    }
)


@dataclass(frozen=True, slots=True)
class TokenFeatureSet:
    submission_id: str
    student_id: str
    assignment_id: str
    submission_hash: str
    ngrams: frozenset[TokenNGram]
    ngram_lines: Mapping[TokenNGram, tuple[int, int]]
    template_ranges: tuple[tuple[int, int], ...]
    token_error: str | None = None


@dataclass(frozen=True, slots=True)
class ASTFeatureSet:
    submission_id: str
    student_id: str
    assignment_id: str
    submission_hash: str
    ngrams: frozenset[ASTNGram]
    ngram_lines: Mapping[ASTNGram, tuple[int, int]]
    template_ranges: tuple[tuple[int, int], ...]
    syntax_error: str | None = None


@dataclass(frozen=True, slots=True)
class SubmissionFeatures:
    submission: Submission
    token: TokenFeatureSet
    ast: ASTFeatureSet


def _covered_lines(ranges: tuple[tuple[int, int], ...]) -> frozenset[int]:
    lines: set[int] = set()
    for start, end in ranges:
        lines.update(range(start, end + 1))
    return frozenset(lines)


def extract_token_features(
    submission: Submission,
    allowed_template: str = "",
    *,
    n: int = 3,
    digest: str | None = None,
) -> TokenFeatureSet:
    if n < 1:
        raise ValueError("n must be >= 1")

    t_ranges = template_ranges(submission.code, allowed_template)
    template_lines = _covered_lines(t_ranges)
    line_count = len(submission.code.splitlines())

    tokens: list[tuple[int, str, int, int]] = []
    token_error: str | None = None

    reader = io.StringIO(submission.code).readline
    try:
        for tok in tokenize.generate_tokens(reader):
            if tok.type in _IGNORED_TOKEN_TYPES:
                continue
            start_line = tok.start[0]
            end_line = tok.end[0]
            if start_line in template_lines and end_line in template_lines:
                continue
            if line_count > 0:
                start_line = max(1, min(start_line, line_count))
                end_line = max(start_line, min(end_line, line_count))
            tokens.append((tok.type, tok.string, start_line, end_line))
    except (tokenize.TokenError, IndentationError) as exc:
        token_error = f"{type(exc).__name__}: {exc}"

    ngram_lines: dict[TokenNGram, tuple[int, int]] = {}
    if len(tokens) >= n:
        for idx in range(len(tokens) - n + 1):
            window = tokens[idx : idx + n]
            gram: TokenNGram = tuple((t_type, t_str) for t_type, t_str, _, _ in window)
            if gram not in ngram_lines:
                span_start = min(item[2] for item in window)
                span_end = max(item[3] for item in window)
                ngram_lines[gram] = (span_start, span_end)

    return TokenFeatureSet(
        submission_id=submission.submission_id,
        student_id=submission.student_id,
        assignment_id=submission.assignment_id,
        submission_hash=submission_hash(submission) if digest is None else digest,
        ngrams=frozenset(ngram_lines.keys()),
        ngram_lines=ngram_lines,
        template_ranges=t_ranges,
        token_error=token_error,
    )


class _ASTNormalizer:
    def __init__(self, template_lines: frozenset[int], line_count: int) -> None:
        self._template_lines = template_lines
        self._line_count = line_count
        self._name_map: dict[str, str] = {}
        self.tokens: list[tuple[str, int, int]] = []

    def _norm_name(self, name: str) -> str:
        if name in _BUILTIN_NAMES:
            return name
        mapped = self._name_map.get(name)
        if mapped is None:
            mapped = f"v{len(self._name_map)}"
            self._name_map[name] = mapped
        return mapped

    def _span(self, node: ast.AST, fallback: tuple[int, int]) -> tuple[int, int]:
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", None)
        if isinstance(start, int):
            s = max(1, min(start, self._line_count)) if self._line_count > 0 else 1
            e = max(s, min(end, self._line_count)) if isinstance(end, int) and self._line_count > 0 else s
            return (s, e)
        return fallback

    def _is_entirely_template(self, node: ast.AST) -> bool:
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", None)
        if not isinstance(start, int):
            return False
        end_line = end if isinstance(end, int) else start
        return all(line in self._template_lines for line in range(start, end_line + 1))

    def visit(self, node: ast.AST, parent_span: tuple[int, int] = (1, 1)) -> None:
        if self._is_entirely_template(node):
            return
        span = self._span(node, parent_span)

        if isinstance(node, (ast.Load, ast.Store, ast.Del)):
            return

        if isinstance(node, ast.FunctionDef):
            header_in_template = getattr(node, "lineno", None) in self._template_lines
            if not header_in_template:
                self.tokens.append((f"FunctionDef:{self._norm_name(node.name)}", span[0], span[1]))
                self.visit(node.args, span)
            else:
                self.tokens.append(("FunctionDef:template_header", span[0], span[1]))
                for arg in node.args.args:
                    self._norm_name(arg.arg)
            for stmt in node.body:
                self.visit(stmt, span)
            return

        if isinstance(node, ast.arg):
            self.tokens.append((f"arg:{self._norm_name(node.arg)}", span[0], span[1]))
            return

        if isinstance(node, ast.Name):
            self.tokens.append((f"Name:{self._norm_name(node.id)}", span[0], span[1]))
            return

        if isinstance(node, ast.Constant):
            val_repr = f"{type(node.value).__name__}:{node.value!r}"
            self.tokens.append((f"Constant:{val_repr}", span[0], span[1]))
            return

        if isinstance(node, ast.Attribute):
            self.tokens.append((f"Attribute:{node.attr}", span[0], span[1]))
            self.visit(node.value, span)
            return

        if isinstance(node, ast.Module):
            for stmt in node.body:
                self.visit(stmt, span)
            return

        self.tokens.append((type(node).__name__, span[0], span[1]))
        for child in ast.iter_child_nodes(node):
            self.visit(child, span)


def extract_ast_features(
    submission: Submission,
    allowed_template: str = "",
    *,
    n: int = 3,
    digest: str | None = None,
) -> ASTFeatureSet:
    if n < 1:
        raise ValueError("n must be >= 1")

    t_ranges = template_ranges(submission.code, allowed_template)
    template_lines = _covered_lines(t_ranges)
    line_count = len(submission.code.splitlines())
    sub_digest = submission_hash(submission) if digest is None else digest

    try:
        tree = ast.parse(submission.code)
    except SyntaxError as exc:
        line_part = f" (line {exc.lineno})" if exc.lineno is not None else ""
        return ASTFeatureSet(
            submission_id=submission.submission_id,
            student_id=submission.student_id,
            assignment_id=submission.assignment_id,
            submission_hash=sub_digest,
            ngrams=frozenset(),
            ngram_lines={},
            template_ranges=t_ranges,
            syntax_error=f"SyntaxError{line_part}: {exc.msg}",
        )

    normalizer = _ASTNormalizer(template_lines, line_count)
    normalizer.visit(tree)
    ast_tokens = normalizer.tokens

    ngram_lines: dict[ASTNGram, tuple[int, int]] = {}
    if len(ast_tokens) >= n:
        for idx in range(len(ast_tokens) - n + 1):
            window = ast_tokens[idx : idx + n]
            gram: ASTNGram = tuple(item[0] for item in window)
            if gram not in ngram_lines:
                span_start = min(item[1] for item in window)
                span_end = max(item[2] for item in window)
                ngram_lines[gram] = (span_start, span_end)

    return ASTFeatureSet(
        submission_id=submission.submission_id,
        student_id=submission.student_id,
        assignment_id=submission.assignment_id,
        submission_hash=sub_digest,
        ngrams=frozenset(ngram_lines.keys()),
        ngram_lines=ngram_lines,
        template_ranges=t_ranges,
        syntax_error=None,
    )


def extract_submission_features(
    submission: Submission,
    allowed_template: str = "",
    *,
    n: int = 3,
) -> SubmissionFeatures:
    digest = submission_hash(submission)
    return SubmissionFeatures(
        submission=submission,
        token=extract_token_features(submission, allowed_template, n=n, digest=digest),
        ast=extract_ast_features(submission, allowed_template, n=n, digest=digest),
    )


def stream_validated_submissions(
    source: SubmissionSource,
    *,
    errors_out: list[dict[str, object]] | None = None,
) -> Iterator[Submission]:
    with source.open() as records:
        for record in records:
            if record.error is not None:
                if errors_out is not None:
                    errors_out.append({"line_no": record.line_no, **record.error.to_dict()})
                continue
            try:
                submission = parse_submission(record.raw)
            except SubmissionError as exc:
                if errors_out is not None:
                    errors_out.append({"line_no": record.line_no, **exc.to_dict()})
                continue
            yield submission


def stream_submission_features(
    source: SubmissionSource,
    assignments: Mapping[str, Assignment],
    *,
    n: int = 3,
    errors_out: list[dict[str, object]] | None = None,
) -> Iterator[SubmissionFeatures]:
    for submission in stream_validated_submissions(source, errors_out=errors_out):
        assignment = assignments.get(submission.assignment_id)
        allowed_template = assignment.allowed_template if assignment is not None else ""
        yield extract_submission_features(submission, allowed_template, n=n)
