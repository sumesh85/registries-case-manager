"""The case manager command line: `python -m cli <command>`. Lives outside `core` so it can load domain packs
(`<domain>.detectors`, `<domain>.sources`).

    python -m cli detect run --domain payments --fixture domains/payments/evals/fixtures/reg11868556.json \
        --case-store cases.db [--check cfs-paid-means-paydb-paid] [--env fixture]
    python -m cli audit verify --case-store cases.db [--anchors cases.db.anchors.jsonl]
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

from core.audit import verify
from core.cases import CaseStore
from core.detectors import run_detector
from core.knowledge import load_bundle

REPO = Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cli", description="BC Registries case manager")
    commands = parser.add_subparsers(dest="command", required=True)

    detect = commands.add_parser("detect", help="the detectors").add_subparsers(dest="action", required=True)
    run = detect.add_parser("run", help="run the domain's detectors and record cases in the case store")
    run.add_argument("--domain", default="payments")
    run.add_argument("--env", choices=["fixture", "test", "prod"], default="fixture")
    run.add_argument("--fixture", type=Path, help="the fixture to read (env fixture)")
    run.add_argument("--case-store", required=True, type=Path)
    run.add_argument("--check", help="run only this check's detector (default: every detector of the domain)")

    audit = commands.add_parser("audit", help="the decision log").add_subparsers(dest="action", required=True)
    check = audit.add_parser("verify", help="recompute the hash chain and check it against every anchor")
    check.add_argument("--case-store", required=True, type=Path)
    check.add_argument("--anchors", type=Path, help="default: <case store>.anchors.jsonl")

    args = parser.parse_args(argv)
    return detect_run(args) if args.command == "detect" else audit_verify(args)


def detect_run(args: argparse.Namespace) -> int:
    if args.env == "prod":
        print("refused: detectors don't run against PROD", file=sys.stderr)
        return 2
    if args.env == "test":
        print("refused: TEST sources aren't built yet", file=sys.stderr)
        return 2
    if not args.fixture or not args.fixture.exists():
        print("env fixture needs --fixture with an existing file", file=sys.stderr)
        return 2
    detectors = importlib.import_module(f"{args.domain}.detectors").DETECTORS
    if args.check and args.check not in detectors:
        print(f"no detector for {args.check} in {args.domain}", file=sys.stderr)
        return 2
    bundle = load_bundle(REPO, args.domain)
    source = importlib.import_module(f"{args.domain}.sources").FixtureSource(args.fixture)
    args.case_store.parent.mkdir(parents=True, exist_ok=True)
    store = CaseStore(args.case_store)
    try:
        for check_id in [args.check] if args.check else list(detectors):
            result = run_detector(detectors[check_id], bundle, source, source.as_of, source.new_input,
                                  store.open_entities(bundle.domain, check_id))
            store.record(result)
            print(f"{check_id}: {len(result.findings)} failed, {len(result.data_quality)} data-quality")
        for case in store.list_cases(bundle.domain, status="open"):
            checks = ", ".join(f["check_id"] for f in case["findings"] if f["status"] == "open")
            print(f"case {case['id']} {case['entity']}: {checks}")
    finally:
        store.close()
    return 0


def audit_verify(args: argparse.Namespace) -> int:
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
