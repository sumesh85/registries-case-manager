"""The case manager command line: `python -m cli <command>`. Lives outside `core` so later subcommands
(`detect run`) can load domain packs.

    python -m cli audit verify --case-store cases.db [--anchors cases.db.anchors.jsonl]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from core.audit import verify


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cli", description="BC Registries case manager")
    commands = parser.add_subparsers(dest="command", required=True)
    audit = commands.add_parser("audit", help="the decision log").add_subparsers(dest="action", required=True)
    check = audit.add_parser("verify", help="recompute the hash chain and check it against every anchor")
    check.add_argument("--case-store", required=True, type=Path)
    check.add_argument("--anchors", type=Path, help="default: <case store>.anchors.jsonl")
    args = parser.parse_args(argv)

    if not args.case_store.exists():
        print(f"no case store at {args.case_store}", file=sys.stderr)
        return 2
    result = verify(args.case_store, args.anchors)
    for problem in result.problems:
        print(f"problem: {problem}")
    print(f"{'intact' if result.ok else 'NOT intact'}: {result.entries} entries, {result.anchors} anchors, "
          f"{result.unanchored} after the last anchor")
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
