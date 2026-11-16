from __future__ import annotations

from school_lab.analyzers import make_report
from school_lab.models import AnalysisContext, AnalysisReport, Finding, Submission


class AIDeclarationAnalyzer:
    """Verifies non-empty AI declaration details when used=True."""

    analyzer_id = "ai_declaration"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        declaration = submission.ai_declaration
        if declaration.used:
            has_tool = isinstance(declaration.tool, str) and bool(declaration.tool.strip())
            has_purpose = isinstance(declaration.purpose, str) and bool(declaration.purpose.strip())
            if not (has_tool and has_purpose):
                explanation = (
                    "Заявлено использование ИИ (used=true), однако не указаны "
                    "непустые поля tool и/или purpose. Требуется проверка преподавателем."
                )
                review_required = True
            else:
                verification_note = (
                    "Студент подтвердил самостоятельную проверку."
                    if declaration.verified_by_student
                    else "Студент не подтвердил самостоятельную проверку; требуется ручной просмотр."
                )
                explanation = (
                    f"Декларация ИИ заполнена (used=true): инструмент={declaration.tool!r}, "
                    f"цель={declaration.purpose!r}. {verification_note}"
                )
                review_required = not declaration.verified_by_student
        else:
            explanation = (
                "Использование ИИ не заявлено (used=false). "
                "Автоматическое определение авторства текста не выполняется."
            )
            review_required = False

        finding = Finding(
            kind="rubric_feedback",
            score=None,
            evidence=(),
            explanation=explanation,
        )
        return make_report(
            submission,
            context,
            self.analyzer_id,
            self.analyzer_version,
            (finding,),
            review_required=review_required,
        )
