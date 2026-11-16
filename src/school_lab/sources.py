from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
import copy
from pathlib import Path
from typing import Protocol

from school_lab.errors import SubmissionError
from school_lab.models import SourceRecord
from school_lab.parsing import decode_json


class SubmissionSource(Protocol):
    """Structural contract for sources yielding submission records inside a managed context."""

    def open(self) -> AbstractContextManager[Iterator[SourceRecord]]: ...


class InMemorySource:
    """In-memory submission source yielding deep copies to keep input collections immutable."""

    def __init__(self, values: Sequence[object]) -> None:
        self._values: tuple[object, ...] = tuple(copy.deepcopy(item) for item in values)

    @contextmanager
    def open(self) -> Iterator[Iterator[SourceRecord]]:
        def _records() -> Iterator[SourceRecord]:
            for line_no, raw in enumerate(self._values, start=1):
                yield SourceRecord(line_no=line_no, raw=copy.deepcopy(raw))

        yield _records()


class JSONLSource:
    """Line-streaming JSONL file source with deterministic context-managed resource cleanup."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.last_closed: bool | None = None

    @contextmanager
    def open(self) -> Iterator[Iterator[SourceRecord]]:
        handle = self.path.open("r", encoding="utf-8")
        try:
            with handle:
                def _records() -> Iterator[SourceRecord]:
                    for line_no, line in enumerate(handle, start=1):
                        try:
                            raw = decode_json(line)
                        except SubmissionError as exc:
                            yield SourceRecord(line_no=line_no, error=exc)
                        else:
                            yield SourceRecord(line_no=line_no, raw=raw)

                yield _records()
        finally:
            self.last_closed = handle.closed
