from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import SubmissionService, import_source
from school_lab.sources import InMemorySource, JSONLSource, SubmissionSource
from tests.helpers import DATA_DIR, sample_raw_submission


def _load_valid_corpus() -> list[dict[str, object]]:
    raw_lines = (DATA_DIR / "submissions.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in raw_lines]


class SourceContractMixin:
    """Shared contract test suite executed against every SubmissionSource implementation."""

    corpus: list[dict[str, object]]

    def make_source(self) -> SubmissionSource:
        raise NotImplementedError

    def test_contract_preserves_order_line_numbers_and_data(self) -> None:
        source = self.make_source()
        with source.open() as records:
            loaded = list(records)
        self.assertEqual([r.line_no for r in loaded], list(range(1, len(self.corpus) + 1)))
        self.assertEqual([r.raw for r in loaded], self.corpus)
        self.assertTrue(all(r.error is None for r in loaded))

    def test_contract_reopening_starts_from_line_one_and_isolates_mutations(self) -> None:
        source = self.make_source()
        with source.open() as first_iter:
            first = next(first_iter)
            assert isinstance(first.raw, dict)
            first.raw["student_id"] = "mutated-by-consumer"

        with source.open() as second_iter:
            second = next(second_iter)
            self.assertEqual(second.line_no, 1)
            assert isinstance(second.raw, dict)
            self.assertEqual(second.raw["student_id"], self.corpus[0]["student_id"])

    def test_contract_import_source_accepts_then_deduplicates(self) -> None:
        source = self.make_source()
        repo = InMemorySubmissionRepository()
        service = SubmissionService(repo)

        first_summary = import_source(source, service)
        second_summary = import_source(source, service)

        self.assertEqual(len(first_summary.accepted), len(self.corpus))
        self.assertEqual(first_summary.duplicate, [])
        self.assertEqual(first_summary.errors, [])

        self.assertEqual(second_summary.accepted, [])
        self.assertEqual(len(second_summary.duplicate), len(self.corpus))
        self.assertEqual(second_summary.errors, [])
        self.assertEqual(len(repo), len(self.corpus))


class TestInMemorySourceContract(SourceContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.corpus = _load_valid_corpus()

    def make_source(self) -> SubmissionSource:
        return InMemorySource(self.corpus)


class TestJSONLSourceContract(SourceContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.corpus = _load_valid_corpus()

    def make_source(self) -> SubmissionSource:
        return JSONLSource(DATA_DIR / "submissions.jsonl")


class TestJSONLResourceLifecycle(unittest.TestCase):
    def test_file_closed_on_normal_exhaustion(self) -> None:
        source = JSONLSource(DATA_DIR / "submissions.jsonl")
        with source.open() as records:
            count = sum(1 for _ in records)
        self.assertEqual(count, 12)
        self.assertIs(source.last_closed, True)

    def test_file_closed_on_early_break(self) -> None:
        source = JSONLSource(DATA_DIR / "submissions.jsonl")
        with source.open() as records:
            for record in records:
                self.assertEqual(record.line_no, 1)
                break
        self.assertIs(source.last_closed, True)

    def test_file_closed_and_exception_propagates_on_consumer_error(self) -> None:
        source = JSONLSource(DATA_DIR / "submissions.jsonl")
        with self.assertRaises(RuntimeError) as ctx:
            with source.open() as records:
                next(records)
                raise RuntimeError("consumer failure")
        self.assertEqual(str(ctx.exception), "consumer failure")
        self.assertIs(source.last_closed, True)

    def test_corrupted_and_blank_lines_do_not_stop_streaming(self) -> None:
        valid_one = sample_raw_submission(submission_id="sub-a")
        valid_two = sample_raw_submission(submission_id="sub-b")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stream.jsonl"
            path.write_text(
                "\n".join(
                    [
                        json.dumps(valid_one, ensure_ascii=False),
                        "",
                        "{broken",
                        json.dumps(valid_two, ensure_ascii=False),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            source = JSONLSource(path)
            repo = InMemorySubmissionRepository()
            summary = import_source(source, SubmissionService(repo))

        self.assertIs(source.last_closed, True)
        self.assertEqual(summary.accepted, ["sub-a", "sub-b"])
        self.assertEqual(
            [(err["line_no"], err["code"]) for err in summary.errors],
            [(2, "invalid_json"), (3, "invalid_json")],
        )

    def test_missing_file_raises_oserror(self) -> None:
        source = JSONLSource(DATA_DIR / "nonexistent.jsonl")
        with self.assertRaises(OSError):
            with source.open() as records:
                next(records)


if __name__ == "__main__":
    unittest.main()
