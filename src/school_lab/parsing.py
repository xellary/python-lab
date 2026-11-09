from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import json
from pathlib import Path

from school_lab.errors import SubmissionError
from school_lab.models import AIDeclaration, Assignment, Submission

SUPPORTED_SCHEMA_VERSION = 1

SUBMISSION_FIELDS: frozenset[str] = frozenset(
    {
        "schema_version",
        "submission_id",
        "student_id",
        "assignment_id",
        "submitted_at",
        "text",
        "code",
        "template_id",
        "ai_declaration",
    }
)
DECLARATION_FIELDS: frozenset[str] = frozenset(
    {
        "used",
        "tool",
        "purpose",
        "verified_by_student",
    }
)
ASSIGNMENT_FIELDS: frozenset[str] = frozenset(
    {
        "assignment_id",
        "allowed_template",
        "requirements",
    }
)


def _reject_repeated_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise SubmissionError(
                "invalid_json",
                key,
                "Повтор ключа в JSON-объекте не допускается",
            )
        result[key] = value
    return result


def _reject_constant(value: str) -> object:
    raise SubmissionError(
        "invalid_json",
        "json",
        f"Нестандартное JSON-значение не допускается: {value}",
    )


def decode_json(line: str) -> object:
    """Decode a single JSON text line strictly (no duplicate keys, no NaN/Infinity)."""
    try:
        return json.loads(
            line,
            object_pairs_hook=_reject_repeated_keys,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise SubmissionError(
            "invalid_json",
            "json",
            f"Ошибка разбора JSON около столбца {exc.colno}",
        ) from exc


def require_object(raw: object, name: str) -> dict[str, object]:
    """Validate that raw is a dict with string keys."""
    if not isinstance(raw, dict) or any(not isinstance(k, str) for k in raw):
        raise SubmissionError(
            "schema_error",
            name,
            "Ожидается JSON-объект со строковыми ключами",
        )
    return raw


def require_fields(
    raw: Mapping[str, object],
    expected: frozenset[str],
    prefix: str = "",
) -> None:
    """Validate exact key set: reject missing required fields and unknown extra fields."""
    missing = expected - raw.keys()
    extra = raw.keys() - expected
    if missing:
        field_name = sorted(missing)[0]
        raise SubmissionError(
            "schema_error",
            f"{prefix}{field_name}",
            "Обязательное поле отсутствует",
        )
    if extra:
        field_name = sorted(extra)[0]
        raise SubmissionError(
            "schema_error",
            f"{prefix}{field_name}",
            "Неизвестное поле не допускается",
        )


def require_string(value: object, name: str, *, nonempty: bool = True) -> str:
    """Validate a strict str without implicit coercion; preserve original content."""
    if not isinstance(value, str):
        raise SubmissionError(
            "schema_error",
            name,
            "Ожидается строка без неявного преобразования типа",
        )
    if nonempty and not value.strip():
        raise SubmissionError(
            "schema_error",
            name,
            "Ожидается непустая строка",
        )
    return value


def optional_string(value: object, name: str) -> str | None:
    """Validate an optional string: None or a non-empty string."""
    if value is None:
        return None
    return require_string(value, name, nonempty=True)


def require_bool(value: object, name: str) -> bool:
    """Validate a strict bool (rejecting ints and strings such as 'false')."""
    if type(value) is not bool:
        raise SubmissionError(
            "schema_error",
            name,
            "Ожидается логическое значение bool",
        )
    return value


def validate_timestamp(value: object) -> str:
    """Validate an ISO 8601 timestamp string that includes an explicit timezone offset."""
    raw_text = require_string(value, "submitted_at", nonempty=True)
    try:
        parsed = datetime.fromisoformat(raw_text)
    except ValueError as exc:
        raise SubmissionError(
            "schema_error",
            "submitted_at",
            "Ожидается дата и время в формате ISO 8601 с часовым поясом",
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SubmissionError(
            "schema_error",
            "submitted_at",
            "Часовой пояс в submitted_at обязателен",
        )
    return raw_text


def parse_submission(raw: object) -> Submission:
    """Validate raw external data and return an immutable Submission without mutating input."""
    data = require_object(raw, "submission")
    require_fields(data, SUBMISSION_FIELDS)

    version = data["schema_version"]
    if type(version) is not int:
        raise SubmissionError(
            "schema_error",
            "schema_version",
            "Ожидается целое число int; bool не допускается",
        )
    if version != SUPPORTED_SCHEMA_VERSION:
        raise SubmissionError(
            "unsupported_version",
            "schema_version",
            f"Поддерживается только версия схемы {SUPPORTED_SCHEMA_VERSION}",
        )

    declaration_data = require_object(data["ai_declaration"], "ai_declaration")
    require_fields(declaration_data, DECLARATION_FIELDS, prefix="ai_declaration.")
    declaration = AIDeclaration(
        used=require_bool(declaration_data["used"], "ai_declaration.used"),
        tool=optional_string(declaration_data["tool"], "ai_declaration.tool"),
        purpose=optional_string(declaration_data["purpose"], "ai_declaration.purpose"),
        verified_by_student=require_bool(
            declaration_data["verified_by_student"],
            "ai_declaration.verified_by_student",
        ),
    )
    if declaration.used and (declaration.tool is None or declaration.purpose is None):
        raise SubmissionError(
            "schema_error",
            "ai_declaration",
            "При used=true поля tool и purpose обязательны и должны быть непустыми",
        )

    text = require_string(data["text"], "text", nonempty=False)
    source_code = require_string(data["code"], "code", nonempty=False)
    if not text.strip() and not source_code.strip():
        raise SubmissionError(
            "schema_error",
            "text/code",
            "Хотя бы одно из полей text или code должно быть непустым",
        )

    return Submission(
        schema_version=version,
        submission_id=require_string(data["submission_id"], "submission_id"),
        student_id=require_string(data["student_id"], "student_id"),
        assignment_id=require_string(data["assignment_id"], "assignment_id"),
        submitted_at=validate_timestamp(data["submitted_at"]),
        text=text,
        code=source_code,
        template_id=optional_string(data["template_id"], "template_id"),
        ai_declaration=declaration,
    )


def parse_assignment(raw: object) -> Assignment:
    """Validate raw assignment definition into an immutable Assignment model."""
    data = require_object(raw, "assignment")
    require_fields(data, ASSIGNMENT_FIELDS)
    assignment_id = require_string(data["assignment_id"], "assignment_id")
    allowed_template = require_string(
        data["allowed_template"],
        "allowed_template",
        nonempty=False,
    )
    raw_requirements = data["requirements"]
    if not isinstance(raw_requirements, list):
        raise SubmissionError(
            "schema_error",
            "requirements",
            "Ожидается список строковых требований",
        )
    requirements = tuple(
        require_string(item, f"requirements[{idx}]")
        for idx, item in enumerate(raw_requirements)
    )
    return Assignment(
        assignment_id=assignment_id,
        allowed_template=allowed_template,
        requirements=requirements,
    )


def load_assignments(path: Path) -> dict[str, Assignment]:
    """Load and validate assignments from a JSON file keyed by assignment_id."""
    raw = decode_json(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = list(raw.values())
    else:
        raise SubmissionError(
            "schema_error",
            "assignments",
            "Файл заданий должен содержать JSON-список или JSON-объект заданий",
        )
    assignments: dict[str, Assignment] = {}
    for item in items:
        assignment = parse_assignment(item)
        if assignment.assignment_id in assignments:
            raise SubmissionError(
                "conflict",
                "assignment_id",
                f"Дублирующийся идентификатор задания: {assignment.assignment_id}",
            )
        assignments[assignment.assignment_id] = assignment
    return assignments
