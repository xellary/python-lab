from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import SubmissionService, import_jsonl_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="school-lab",
        description="Приём и валидация учебных сдач из JSONL",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    import_cmd = subcommands.add_parser(
        "import",
        help="Импортировать сдачи из JSONL-файла и вывести JSON-отчёт",
    )
    import_cmd.add_argument("path", type=Path, help="Путь к JSONL-файлу со сдачами")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run CLI and return explicit exit code (0=ok, 1=row errors, 2=source error)."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "import":
        repository = InMemorySubmissionRepository()
        service = SubmissionService(repository)
        try:
            summary = import_jsonl_path(args.path, service)
        except (OSError, UnicodeError) as exc:
            print(
                json.dumps(
                    {"code": "source_unavailable", "message": str(exc)},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        print(json.dumps(summary.to_dict(), ensure_ascii=False))
        return 1 if summary.errors else 0

    return 2


def cli_entry() -> None:
    """Console script entry point registered in pyproject.toml."""
    raise SystemExit(main())


if __name__ == "__main__":
    cli_entry()
