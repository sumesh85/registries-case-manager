"""Gemma 4 on Vertex AI (add-investigator-agent design D2, tasks 1.6 and 1.7): configuration checks, short-lived
tokens against a stub endpoint, one logged retry of a rate-limit refusal and no other, the served model name on the run, and fixture cases only.
No call reaches Google."""

from __future__ import annotations

import asyncio
import json
import sys

import httpx2
import pytest
import yaml
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError

from agent.config import AgentConfig, Budgets, ConfigRefused, ModelConfig, load_config, vertex_base_url
from agent.runtime import ACCEPTED, LoggedModel, cloud_refusal, google_token_provider, run_case, \
    server_client, vertex_model
from core.audit import DecisionLog
from core.cases import CaseStore
from core.detectors import run_detector
from payments.detectors import DETECTORS
from payments.sources import FixtureSource
from tests.conftest import FIXTURE, REPO
from tests.test_agent import CHECK, CMAP_FILE, cite, record, scripted

PROJECT = "test-project"


def vertex(location: str = "global") -> AgentConfig:
    return AgentConfig(model=ModelConfig(name="google/gemma-4-26b-a4b-it-maas", location=location,
                                         project=PROJECT, seed=42, reasoning_effort=None),
                       budgets=Budgets(), cloud_allowlist=(("aiplatform.googleapis.com", "global"),))


def write(tmp_path, model: dict, local: dict | None = None, allow=({"host": "aiplatform.googleapis.com",
                                                                     "location": "global"},)):
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump({"model": model, "cloud_allowlist": list(allow)}))
    if local is not None:
        (tmp_path / "local.yaml").write_text(yaml.safe_dump(local))
    return path


VERTEX = {"name": "google/gemma-4-26b-a4b-it-maas", "location": "global"}


# ---- configuration ----------------------------------------------------------------------------------------------


def test_committed_vertex_config_loads_with_a_local_project(tmp_path):
    local = tmp_path / "local.yaml"
    local.write_text("gcp_project: test-project\n")
    config = load_config(REPO / "config/agent.yaml", local=local)
    assert config.model.project == "test-project"
    assert vertex_base_url(config.model) == ("https://aiplatform.googleapis.com/v1/projects/test-project/locations/"
                                             "global/endpoints/openapi")


def test_project_must_come_from_local_config(tmp_path):
    with pytest.raises(ConfigRefused, match="gcp_project"):
        load_config(write(tmp_path, VERTEX))


@pytest.mark.parametrize("model, allow, error", [
    ({**VERTEX, "location": "us-central1"}, None, "allowlist"),
    ({**VERTEX, "name": "google/gemma-latest"}, None, "moving alias"),
    ({**VERTEX, "api_key": "x"}, None, "API key"),
    (VERTEX, [], "allowlist"),
])
def test_bad_vertex_config_is_refused(tmp_path, model, allow, error):
    args = {} if allow is None else {"allow": allow}
    with pytest.raises(ConfigRefused, match=error):
        load_config(write(tmp_path, model, {"gcp_project": PROJECT}, **args))


def test_api_key_in_the_environment_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "x")
    with pytest.raises(ConfigRefused, match="GOOGLE_API_KEY"):
        load_config(write(tmp_path, VERTEX, {"gcp_project": PROJECT}))


# ---- tokens and retries against a stub endpoint -------------------------------------------------------------------


def completion(text: str = "hello") -> dict:
    return {"id": "c1", "object": "chat.completion", "created": 0, "model": "google/gemma-4-26b-a4b-it-maas-001",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


class FakeCredentials:
    """Stands in for google-auth credentials: a token that is invalid until refreshed, and can expire."""

    def __init__(self):
        self.token, self.valid, self.refreshes = None, False, 0

    def refresh(self, request):
        self.refreshes += 1
        self.token, self.valid = f"token-{self.refreshes}", True


def test_each_call_carries_a_short_lived_token_refreshed_when_it_expires():
    seen = []

    def handler(request):
        assert str(request.url).startswith(vertex_base_url(vertex().model))
        seen.append(request.headers["authorization"])
        return httpx2.Response(200, json=completion())

    creds = FakeCredentials()
    model = vertex_model(vertex(), token_provider=google_token_provider(creds),
                         http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    agent = Agent(model)
    asyncio.run(agent.run("one"))
    creds.valid = False  # the token expires between two calls of one run
    asyncio.run(agent.run("two"))
    assert seen == ["Bearer token-1", "Bearer token-2"] and creds.refreshes == 2


def stub_vertex(statuses: list[int]):
    """A Vertex model on a stub endpoint answering with `statuses` in turn (200 is a completion); returns the
    model and the list of calls made."""
    calls = []

    def handler(request):
        status = statuses[min(len(calls), len(statuses) - 1)]
        calls.append(status)
        if status == 200:
            return httpx2.Response(200, json=completion())
        return httpx2.Response(status, json={"error": {"code": status, "message": "request queue is full",
                                                       "status": "RESOURCE_EXHAUSTED"}})

    async def token():
        return "t"

    return vertex_model(vertex(), token_provider=token,
                        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))), calls


def logged(tmp_path, model):
    CaseStore(tmp_path / "cases.db").close()
    log = DecisionLog.open(tmp_path / "cases.db")
    return LoggedModel(model, log, "run-r", 1, rate_limit_retry_seconds=0), log


def test_the_client_library_sends_nothing_again():
    model, calls = stub_vertex([429])
    with pytest.raises(ModelAPIError):
        asyncio.run(Agent(model).run("hi"))
    assert calls == [429]


def test_a_rate_limit_refusal_is_retried_once_and_both_calls_are_logged(tmp_path):
    model, calls = stub_vertex([429, 200])
    wrapped, log = logged(tmp_path, model)
    assert asyncio.run(Agent(wrapped).run("hi")).output == "hello"
    entries = log.entries("model_call")
    assert calls == [429, 200]
    assert [(e["outcome"], e.get("status_code"), e.get("retry_in_seconds")) for e in entries] == [
        ("error", 429, 0), ("ok", None, None)]


def test_a_second_rate_limit_refusal_ends_the_call(tmp_path):
    model, calls = stub_vertex([429, 429, 200])
    wrapped, log = logged(tmp_path, model)
    with pytest.raises(ModelAPIError):
        asyncio.run(Agent(wrapped).run("hi"))
    assert calls == [429, 429]
    assert [e["retry_in_seconds"] for e in log.entries("model_call")] == [0, None]


def test_other_failures_are_not_retried(tmp_path):
    model, calls = stub_vertex([503, 200])
    wrapped, log = logged(tmp_path, model)
    with pytest.raises(ModelAPIError):
        asyncio.run(Agent(wrapped).run("hi"))
    assert calls == [503]


def test_vertex_model_asks_for_no_json_mode():
    async def token():
        return "t"

    profile = vertex_model(vertex(), token_provider=token).profile
    assert profile["supports_json_object_output"] is False and profile["supports_json_schema_output"] is False


# ---- fixture cases only, and the served model on the run ----------------------------------------------------------


def test_cloud_model_refuses_a_case_not_from_a_fixture():
    assert cloud_refusal(vertex(), {"provenance": {"source": "fixture:REG11868556"}}) is None
    assert "fixture" in cloud_refusal(vertex(), {"provenance": {"source": "test:pay-db"}})
    assert "fixture" in cloud_refusal(vertex(), {})


@pytest.fixture
def db(tmp_path, bundle, as_of):
    path = tmp_path / "cases.db"
    store = CaseStore(path)
    store.record(run_detector(DETECTORS[CHECK], bundle, FixtureSource(FIXTURE), as_of, {"files": [CMAP_FILE]}))
    store.close()
    return path


def test_fixture_case_runs_on_the_cloud_config_and_records_where_and_as_what(db, bundle):
    cites = [cite("r1", "findings.0.evidence.cfs_invoice.amount_due", "0")]
    log = DecisionLog.open(db)
    try:
        out = asyncio.run(run_case(1, bundle, vertex(), server_client(
            [sys.executable, "-m", "payments.mcp_server", "--case-store", str(db), "--fixture", str(FIXTURE),
             "--caller", "test-agent", "--run-id", "run-v"], cwd=str(REPO)), scripted(("final", record(cites)))[0], log,
            run_id="run-v"))
    finally:
        log.db.close()
    assert out.status == ACCEPTED, (out.reason, out.rejections)
    p = out.provenance
    assert p["location"] == "global" and p["served_as"]
    log = DecisionLog.open(db)
    try:
        started = [json.loads(r[0]) for r in log.db.execute("SELECT body FROM audit_log WHERE kind = 'agent_run_started'")]
    finally:
        log.db.close()
    assert started and started[-1]["location"] == "global"
