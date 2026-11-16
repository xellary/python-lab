from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import math
from typing import Protocol
from uuid import uuid4

from school_lab.errors import AnalysisFailure
from school_lab.hashing import config_hash, submission_hash
from school_lab.models import (
    AnalysisContext,
    AnalysisReport,
    Evidence,
    Finding,
    Submission,
)

VALID_FINDING_KINDS: frozenset[str] = frozenset(
    {"similarity", "rubric_feedback", "processing_error"}
)
VALID_EVIDENCE_FIELDS: frozenset[str] = frozenset({"text", "code"})


class Analyzer(Protocol):
    """Structural contract for synchronous, interchangeable submission analyzers."""

    @property
    def analyzer_id(self) -> str: ...

    @property
    def analyzer_version(self) -> str: ...

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport: ...


def validate_report(
    report: AnalysisReport,
    submission: Submission,
    context: AnalysisContext,
) -> None:
    """Validate report invariants at the boundary before returning it to callers."""
    if not isinstance(report, AnalysisReport):
        raise AnalysisFailure("Ожидается объект AnalysisReport")

    if (
        report.submission_id != submission.submission_id
        or report.submission_hash != submission_hash(submission)
    ):
        raise AnalysisFailure("Отчёт ссылается на другую сдачу или другую версию содержимого")

    if report.config_hash != config_hash(context):
        raise AnalysisFailure("Отчёт сформирован для другой конфигурации анализа")

    if (
        not isinstance(report.report_id, str)
        or not report.report_id.strip()
        or not isinstance(report.analyzer_id, str)
        or not report.analyzer_id.strip()
        or not isinstance(report.analyzer_version, str)
        or not report.analyzer_version.strip()
    ):
        raise AnalysisFailure("Поля report_id, analyzer_id и analyzer_version обязательны")

    if type(report.review_required) is not bool:
        raise AnalysisFailure("Поле review_required должно иметь тип bool")

    if not isinstance(report.created_at, str):
        raise AnalysisFailure("Поле created_at должно быть строкой ISO 8601")
    try:
        created = datetime.fromisoformat(report.created_at)
    except ValueError as exc:
        raise AnalysisFailure("Поле created_at имеет неверный формат ISO 8601") from exc
    if created.tzinfo is None or created.utcoffset() is None:
        raise AnalysisFailure("Поле created_at должно содержать часовой пояс")

    if not isinstance(report.findings, tuple):
        raise AnalysisFailure("Поле findings должно быть кортежем объектов Finding")

    for finding in report.findings:
        if not isinstance(finding, Finding):
            raise AnalysisFailure("Каждый элемент findings должен быть Finding")
        if finding.kind not in VALID_FINDING_KINDS:
            raise AnalysisFailure(f"Неизвестный тип наблюдения kind={finding.kind!r}")
        if finding.score is not None:
            if (
                type(finding.score) not in (int, float)
                or not math.isfinite(finding.score)
                or not 0 <= finding.score <= 1
            ):
                raise AnalysisFailure("score должен быть конечным числом от 0 до 1 либо None")
        if not isinstance(finding.explanation, str) or not finding.explanation.strip():
            raise AnalysisFailure("Пояснение explanation в Finding не может быть пустым")
        if not isinstance(finding.evidence, tuple):
            raise AnalysisFailure("Поле evidence должно быть кортежем объектов Evidence")

        for item in finding.evidence:
            if not isinstance(item, Evidence):
                raise AnalysisFailure("Каждый элемент evidence должен быть Evidence")
            if item.submission_id != submission.submission_id:
                raise AnalysisFailure("Evidence ссылается на чужой submission_id")
            if item.field not in VALID_EVIDENCE_FIELDS:
                raise AnalysisFailure(f"Недопустимое поле evidence.field={item.field!r}")
            if type(item.start_line) is not int or type(item.end_line) is not int:
                raise AnalysisFailure("Границы строк evidence должны иметь тип int")
            lines = getattr(submission, item.field).splitlines()
            if not 1 <= item.start_line <= item.end_line <= len(lines):
                raise AnalysisFailure(
                    f"Диапазон evidence ({item.start_line}..{item.end_line}) "
                    f"выходит за пределы поля {item.field} ({len(lines)} строк)"
                )


def make_report(
    submission: Submission,
    context: AnalysisContext,
    analyzer_id: str,
    analyzer_version: str,
    findings: tuple[Finding, ...],
    *,
    review_required: bool = False,
    id_factory: Callable[[], str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> AnalysisReport:
    """Build and boundary-validate an AnalysisReport."""
    generate_id = (lambda: str(uuid4())) if id_factory is None else id_factory
    now = (lambda: datetime.now(timezone.utc)) if clock is None else clock
    report = AnalysisReport(
        report_id=generate_id(),
        submission_id=submission.submission_id,
        submission_hash=submission_hash(submission),
        analyzer_id=analyzer_id,
        analyzer_version=analyzer_version,
        config_hash=config_hash(context),
        findings=findings,
        created_at=now().isoformat(),
        review_required=review_required,
    )
    validate_report(report, submission, context)
    return report


def nonempty_line_numbers(text: str) -> tuple[int, ...]:
    """Return 1-based line numbers of non-empty lines without mutating the source text."""
    return tuple(
        line_no
        for line_no, line in enumerate(text.splitlines(), start=1)
        if line.strip()
    )


class LengthAnalyzer:
    """Counts non-empty lines in text and code without assigning a numeric quality score."""

    analyzer_id = "length"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        text_lines = nonempty_line_numbers(submission.text)
        code_lines = nonempty_line_numbers(submission.code)
        evidence = tuple(
            Evidence(
                submission_id=submission.submission_id,
                field=field_name,
                start_line=line_no,
                end_line=line_no,
            )
            for field_name, numbers in (("text", text_lines), ("code", code_lines))
            for line_no in numbers
        )
        finding = Finding(
            kind="rubric_feedback",
            score=None,
            evidence=evidence,
            explanation=(
                f"Непустые строки: text={len(text_lines)}, code={len(code_lines)}. "
                "Количество строк является справочной метрикой и не оценивает корректность решения."
            ),
        )
        return make_report(
            submission,
            context,
            self.analyzer_id,
            self.analyzer_version,
            (finding,),
        )


def template_ranges(source_code: str, template: str) -> tuple[tuple[int, int], ...]:
    """Find exact full-line matches of template in source_code as 1-based inclusive ranges."""
    if not template.strip():
        return ()
    source_lines = source_code.splitlines()
    template_lines = template.splitlines()
    width = len(template_lines)
    if width == 0 or width > len(source_lines):
        return ()
    return tuple(
        (index + 1, index + width)
        for index in range(len(source_lines) - width + 1)
        if source_lines[index : index + width] == template_lines
    )


class TemplateAnalyzer:
    """Detects exact full-line matches with the assignment's allowed starter template."""

    analyzer_id = "template"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        if submission.assignment_id != context.assignment.assignment_id:
            raise AnalysisFailure(
                "Контекст относится к другому заданию: "
                f"{context.assignment.assignment_id} != {submission.assignment_id}"
            )
        ranges = template_ranges(submission.code, context.assignment.allowed_template)
        evidence = tuple(
            Evidence(
                submission_id=submission.submission_id,
                field="code",
                start_line=start,
                end_line=end,
            )
            for start, end in ranges
        )
        if ranges:
            explanation = (
                f"Найдены точные блоки разрешённого шаблона задания: {len(ranges)}. "
                "Совпадение с разрешённым шаблоном допустимо и не является основанием для санкций."
            )
        else:
            explanation = (
                "Точные совпадения с разрешённым шаблоном задания не найдены. "
                "Нечёткое сходство и AST-анализ не выполнялись."
            )
        finding = Finding(
            kind="similarity",
            score=None,
            evidence=evidence,
            explanation=explanation,
        )
        return make_report(
            submission,
            context,
            self.analyzer_id,
            self.analyzer_version,
            (finding,),
        )


class AnalyzerRegistry:
    """Explicit factory registry mapping analyzer names to zero-argument factories."""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[[], Analyzer]] = {}

    def register(self, name: str, factory: Callable[[], Analyzer]) -> None:
        if not isinstance(name, str) or not name.strip():
            raise AnalysisFailure("Имя анализатора должно быть непустой строкой")
        if name in self._factories:
            raise AnalysisFailure(f"Анализатор с именем {name!r} уже зарегистрирован")
        self._factories[name] = factory

    def create(self, name: str) -> Analyzer:
        try:
            factory = self._factories[name]
        except KeyError as exc:
            raise AnalysisFailure(f"Неизвестный анализатор: {name}") from exc
        analyzer = factory()
        if analyzer.analyzer_id != name:
            raise AnalysisFailure(
                f"Имя регистрации {name!r} не совпадает с analyzer_id={analyzer.analyzer_id!r}"
            )
        return analyzer

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories.keys())


def build_default_registry() -> AnalyzerRegistry:
    """Create a fresh registry pre-populated with the standard Lab 1 analyzers."""
    registry = AnalyzerRegistry()
    registry.register("length", LengthAnalyzer)
    registry.register("template", TemplateAnalyzer)
    return registry
