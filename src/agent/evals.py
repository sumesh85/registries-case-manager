"""Replay eval: run each runnable replay k times through the real MCP server on its fixture, grade every run by
code, and report pass^k per replay with tokens and latency. Replays that can't run are listed with the reason.

    uv run python -m agent.evals --domain payments --k 3 [--replay REF-PREFIX] [--out runs/evals]
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

from pydantic_ai.models import Model  # noqa: E402

from agent.config import AgentConfig, check_served_digest, load_config  # noqa: E402
from agent.runtime import build_model, run_case, server_client  # noqa: E402
from core.audit import DecisionLog  # noqa: E402
from core.grading import grade, pass_k  # noqa: E402
from core.knowledge import Bundle, load_bundle  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


def run_suite(replays: list[Any], bundle: Bundle, config: AgentConfig, model_for_run: Callable[[], Model], k: int,
              out: Path, repo: Path = REPO) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    m = config.model
    report: dict[str, Any] = {"model": m.name, "digest": m.digest or None, "server": m.server,
                              "location": m.location or "local", "bundle_hash": bundle.hash, "k": k,
                              "served_as": [], "replays": [], "skipped": []}
    for replay in replays:
        if replay.skip:
            report["skipped"].append({"ref": replay.ref, "check": replay.expected.check, "why": replay.skip})
            continue
        with tempfile.TemporaryDirectory() as tmp:
            case = replay.prepare(repo, bundle, Path(tmp))
            if isinstance(case, str):
                report["skipped"].append({"ref": replay.ref, "check": replay.expected.check, "why": case})
                continue
            runs, grades = [], []
            for i in range(k):
                started = time.monotonic()
                log, run_id = DecisionLog.open(case.case_store), str(uuid.uuid4())
                command = [*case.server_command, "--run-id", run_id]  # the server logs its calls under the run's ID
                try:
                    outcome = asyncio.run(run_case(case.case_id, case.bundle, config,
                                                   server_client(command, cwd=str(repo)), model_for_run(), log,
                                                   run_id=run_id))
                finally:
                    log.db.close()
                g = grade(outcome.status, outcome.record, outcome.reason, replay.expected)
                grades.append(g)
                run_file = out / f"{outcome.run_id}.json"
                run_file.write_text(outcome.to_json(), encoding="utf-8")
                for name in outcome.provenance.get("served_as", []):
                    if name not in report["served_as"]:
                        report["served_as"].append(name)
                runs.append({"run": i + 1, "passed": g.passed, "failures": g.failures, "status": outcome.status,
                             "seconds": round(time.monotonic() - started, 1), "usage": outcome.usage,
                             "rejections": len(outcome.rejections), "file": run_file.name,
                             "topics_fetched": [p["args"]["name"] for p in outcome.path
                                                if p["tool"] == "get_topic" and p["outcome"] == "ok"]})
        report["replays"].append({"ref": replay.ref, "check": replay.expected.check,
                                  "expected": asdict(replay.expected), "bundle_hash": case.bundle.hash,
                                  "pass_k": pass_k(grades), "passes": f"{sum(g.passed for g in grades)}/{k}",
                                  "runs": runs})
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out / "report.md").write_text(render(report), encoding="utf-8")
    return report


def render(report: dict[str, Any]) -> str:
    lines = [f"# Agent eval: {report['model']}", "",
             (f"Digest `{report['digest']}`" if report.get("digest") else
              f"Server {report.get('server')} ({report.get('location')}), weights not pinned; served as "
              f"{', '.join(report.get('served_as') or []) or 'unknown'}") +
             f", bundle `{report['bundle_hash'][:12]}`, k = {report['k']}.", "",
             "| Replay | Check | pass^k | Passes | Mean s | Mean tokens in/out | Topics fetched | Failures |",
             "|---|---|---|---|---|---|---|---|"]
    for r in report["replays"]:
        n = len(r["runs"]) or 1
        secs = sum(x["seconds"] for x in r["runs"]) / n
        tin = sum(x["usage"].get("input_tokens", 0) for x in r["runs"]) // n
        tout = sum(x["usage"].get("output_tokens", 0) for x in r["runs"]) // n
        fails = "; ".join(sorted({f for x in r["runs"] for f in x["failures"]}))[:300] or "-"
        fetched = "; ".join(", ".join(x.get("topics_fetched") or []) or "none" for x in r["runs"])
        lines.append(f"| {r['ref']} | `{r['check']}` | {'pass' if r['pass_k'] else 'fail'} | {r['passes']} | "
                     f"{secs:.0f} | {tin}/{tout} | {fetched} | {fails} |")
    lines += ["", "## Not run", "", "| Replay | Check | Why |", "|---|---|---|"]
    lines += [f"| {s['ref']} | `{s['check']}` | {s['why']} |" for s in report["skipped"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agent.evals", description=__doc__.splitlines()[0])
    parser.add_argument("--domain", default="payments")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--replay", default=None, help="run only replays whose ref starts with this")
    parser.add_argument("--config", type=Path, default=REPO / "config/agent.yaml")
    parser.add_argument("--out", type=Path, default=REPO / "runs/evals" / time.strftime("%Y%m%d-%H%M%S"))
    args = parser.parse_args(argv)
    config = load_config(args.config)
    check_served_digest(config.model)
    bundle = load_bundle(REPO, args.domain)
    replays = importlib.import_module(f"{args.domain}.replays").load_replays(REPO)
    if args.replay:
        replays = [r for r in replays if r.ref.startswith(args.replay)]
    report = run_suite(replays, bundle, config, lambda: build_model(config), args.k, args.out)
    print(render(report))
    print(f"-> {args.out}")


if __name__ == "__main__":
    main()
