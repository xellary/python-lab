from __future__ import annotations

from dataclasses import asdict
import hashlib
import json

from school_lab.models import AnalysisContext, Submission


def canonical_json(value: object) -> str:
    """Serialize a JSON-compatible value into a stable, deterministic string."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def stable_hash(value: object) -> str:
    """Compute a deterministic SHA-256 hex digest of a canonical JSON payload."""
    encoded = canonical_json(value).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def submission_hash(value: Submission) -> str:
    """Compute the stable SHA-256 digest of a validated immutable Submission."""
    return stable_hash(asdict(value))


def config_hash(context: AnalysisContext) -> str:
    """Compute the stable SHA-256 digest of an AnalysisContext configuration."""
    return stable_hash(context.config_payload())
