"""Investigate one case with the configured model and write the outcome as JSON.

    uv run python -m agent --case-store cases.db --fixture domains/payments/evals/fixtures/reg11868556.json \
        --case-id 1 [--config config/agent.yaml] [--out runs/]

The domain's MCP server is started as a stdio subprocess for the run, with the run ID as its log key.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

from agent.config import load_config  # noqa: E402
from agent.runtime import build_model, run_case, server_client  # noqa: E402
from core.audit import DecisionLog  # noqa: E402
from core.knowledge import load_bundle  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agent", description=__doc__.splitlines()[0])
    parser.add_argument("--domain", default="payments")
    parser.add_argument("--case-store", required=True, type=Path)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--case-id", required=True, type=int)
    parser.add_argument("--config", type=Path, default=REPO / "config/agent.yaml")
    parser.add_argument("--out", type=Path, default=REPO / "runs")
    args = parser.parse_args(argv)
    if not args.case_store.exists():
        sys.exit(f"no case store at {args.case_store}; open cases first with `python -m cli detect run`")

    config = load_config(args.config)
    bundle = load_bundle(REPO, args.domain)
    run_id = str(uuid.uuid4())
    command = [sys.executable, "-m", f"{args.domain}.mcp_server", "--case-store", str(args.case_store.resolve()),
               "--fixture", str(args.fixture.resolve()), "--caller", "investigator-agent", "--run-id", run_id]
    log = DecisionLog.open(args.case_store)
    try:
        outcome = asyncio.run(run_case(args.case_id, bundle, config, server_client(command, cwd=str(REPO)),
                                       build_model(config), log, run_id=run_id))
    finally:
        log.db.close()
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"{run_id}.json"
    path.write_text(outcome.to_json(), encoding="utf-8")
    print(f"{outcome.status}: {outcome.reason or 'record accepted'} ({outcome.seconds}s) -> {path}")


if __name__ == "__main__":
    main()
