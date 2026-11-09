from __future__ import annotations

import copy
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"


def sample_raw_submission(**updates: object) -> dict[str, object]:
    """Return a fresh valid raw submission dict with optional field overrides."""
    base: dict[str, object] = {
        "schema_version": 1,
        "submission_id": "sub-001",
        "student_id": "student-001",
        "assignment_id": "assignment-01",
        "submitted_at": "2026-09-01T10:01:00+03:00",
        "text": "Учебное решение с пояснением алгоритма.",
        "code": (
            "from typing import Iterable\n\n"
            "def solve(values: Iterable[int]) -> int:\n"
            "    return sum(x * x for x in values if x >= 0)\n"
        ),
        "template_id": "template-01",
        "ai_declaration": {
            "used": False,
            "tool": None,
            "purpose": None,
            "verified_by_student": True,
        },
    }
    base.update(updates)
    return copy.deepcopy(base)
