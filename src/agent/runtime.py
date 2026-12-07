"""Run the investigator on one case: Pydantic AI drives the loop; context, result IDs, data blocks, the record
checks and the wall-time budget are ours. Nothing it proposes is executed.

The domain's MCP server runs as a stdio subprocess for the run. The final answer is the reasoning record as JSON
text (prompted output), not a tool call: Gemma 4's tool-call parsing failed on the large nested record
in the serving spike. A reply that isn't valid JSON and a rejected record share one repair attempt,
which Pydantic AI enforces; then the case goes to staff.

Every model call, knowledge fetch and the run's start and end go to the decision log (the MCP server logs its own
tool calls under the same run ID). If an entry can't be written the run stops, nothing more is sent to the model,
and the run is marked failed.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from fastmcp.client import Client
from opentelemetry import trace
from fastmcp.client.transports import StdioTransport
from pydantic_ai import Agent, ModelRetry, capture_run_messages
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.capabilities.instrumentation import Instrumentation
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models import Model
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.models.instrumented import InstrumentationSettings
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.output import PromptedOutput, StructuredDict
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage, UsageLimits

from agent.config import AgentConfig, vertex_base_url
from core import agent_context, reasoning
from core.audit import AuditUnavailable, DecisionLog, digest
from core.knowledge import Bundle

ACCEPTED, HANDED_TO_STAFF, REFUSED, FAILED = "accepted", "handed_to_staff", "refused", "failed"
CALLER = "investigator-agent"


@dataclass
class RunOutcome:
    run_id: str
    case_id: int
    status: str
    reason: str | None = None
    record: dict[str, Any] | None = None
    rejections: list[list[str]] = field(default_factory=list)
    path: list[dict[str, Any]] = field(default_factory=list)  # every tool call, as the runtime made it
    results: dict[str, Any] = field(default_factory=dict)  # result ID -> what the tool returned
    usage: dict[str, int] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    messages: list[Any] = field(default_factory=list)  # prompts and responses, kept with the run only (D7)
    seconds: float = 0.0

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, default=str)


CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def google_token_provider(credentials: Any = None):
    """An async callable returning a short-lived OAuth access token from Application Default Credentials, refreshed
    when expired or about to expire. The OpenAI client calls it before every request; no key is ever stored."""
    import google.auth
    from google.auth.transport.requests import Request

    creds = credentials
    lock = asyncio.Lock()

    async def token() -> str:
        nonlocal creds
        async with lock:
            if creds is None:
                creds, _ = await asyncio.to_thread(google.auth.default, scopes=[CLOUD_SCOPE])
            if not creds.valid:  # also false within google-auth's refresh margin before expiry
                await asyncio.to_thread(creds.refresh, Request())
            return creds.token

    return token


def vertex_model(config: AgentConfig, token_provider: Any = None, http_client: Any = None) -> Model:
    """Gemma 4 on Vertex AI through its OpenAI-compatible endpoint, with prompted JSON output: Vertex is asked for no
    JSON mode, and the record is validated by our checks instead (design D2)."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(base_url=vertex_base_url(config.model), api_key=token_provider or google_token_provider(),
                         max_retries=0, timeout=config.model.request_timeout_seconds, http_client=http_client)
    provider = OpenAIProvider(openai_client=client)
    profile = {**provider.model_profile(config.model.name), "supports_json_object_output": False,
               "supports_json_schema_output": False}
    return OpenAIChatModel(config.model.name, provider=provider, profile=profile)


def build_model(config: AgentConfig) -> Model:
    return vertex_model(config)


def model_settings(config: AgentConfig) -> OpenAIChatModelSettings:
    m = config.model
    # No retries in the client library: a failed request is never silently sent again. The one exception, a
    # rate-limit refusal, is retried once by LoggedModel, where both calls are logged.
    settings = OpenAIChatModelSettings(max_tokens=m.max_tokens_per_call, temperature=m.temperature, seed=m.seed,
                                       timeout=m.request_timeout_seconds, max_retries=0)
    if m.reasoning_effort:
        settings["extra_body"] = {"reasoning_effort": m.reasoning_effort}
    return settings


def server_client(command: list[str], cwd: str | None = None) -> Client:
    return Client(StdioTransport(command=command[0], args=command[1:], cwd=cwd))


class LoggedModel(WrapperModel):
    """Logs every model call (hashes of what was sent and returned, tokens, outcome) before the run goes on.

    A rate-limit refusal (HTTP 429) is sent once more after `rate_limit_retry_seconds`; any other failure, and a
    second refusal, ends the call. Both attempts are logged, and the wait counts against the run's wall time."""

    def __init__(self, wrapped: Model, log: DecisionLog, run_id: str, case_id: int,
                 rate_limit_retry_seconds: float = 30):
        super().__init__(wrapped)
        self.log, self.run_id, self.case_id = log, run_id, case_id
        self.rate_limit_retry_seconds = rate_limit_retry_seconds
        self.served_as: set[str] = set()  # model names the server reported; the only pin a provider-hosted model has

    async def request(self, messages, model_settings, model_request_parameters):
        body = {"model": self.wrapped.model_name, "input_hash": digest(ModelMessagesTypeAdapter.dump_python(
            messages, mode="json"))}
        for attempt in (1, 2):
            try:
                response = await super().request(messages, model_settings, model_request_parameters)
                break
            except Exception as exc:
                retry = attempt == 1 and isinstance(exc, ModelHTTPError) and exc.status_code == 429
                self.log.append("model_call", self.run_id, {
                    **body, "outcome": "error", "error": type(exc).__name__,
                    "status_code": getattr(exc, "status_code", None),
                    "retry_in_seconds": self.rate_limit_retry_seconds if retry else None}, self.case_id)
                if not retry:
                    raise
                await asyncio.sleep(self.rate_limit_retry_seconds)
        if response.model_name:
            self.served_as.add(response.model_name)
        self.log.append("model_call", self.run_id, {
            **body, "served_as": response.model_name, "output_hash": digest(ModelMessagesTypeAdapter.dump_python([response], mode="json")),
            "input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens,
            "outcome": "ok"}, self.case_id)
        return response


async def run_case(case_id: int, bundle: Bundle, config: AgentConfig, client: Client, model: Model, log: DecisionLog,
                   tracer_provider: Any = None, run_id: str | None = None) -> RunOutcome:
    """Investigate one open case. `client` connects to the case's domain MCP server; `model` is the LLM; `log` is
    the decision log of the case store the server reads."""
    tracer = trace.get_tracer("case-manager", tracer_provider=tracer_provider)
    with tracer.start_as_current_span("agent_run", attributes={"case.id": case_id}):
        return await _logged_run(case_id, bundle, config, client, model, log, tracer_provider, run_id)


async def _logged_run(case_id: int, bundle: Bundle, config: AgentConfig, client: Client, model: Model,
                      log: DecisionLog, tracer_provider: Any, run_id: str | None) -> RunOutcome:
    outcome = RunOutcome(run_id=run_id or str(uuid.uuid4()), case_id=case_id, status=HANDED_TO_STAFF)
    m = config.model
    outcome.provenance = {"bundle_hash": bundle.hash, "model": m.name, "location": m.location, "served_as": [],
                          "budgets": asdict(config.budgets)}
    started = time.monotonic()
    try:
        log.append("agent_run_started", outcome.run_id, {
            "bundle_hash": bundle.hash, "model": m.name, "location": m.location, "config_hash": digest(asdict(config))}, case_id)
    except AuditUnavailable as exc:
        outcome.status, outcome.reason = FAILED, str(exc)
        return outcome
    logged = LoggedModel(model, log, outcome.run_id, case_id, m.rate_limit_retry_seconds)
    try:
        await _investigate(outcome, case_id, bundle, config, client, logged, log, tracer_provider)
    except AuditUnavailable as exc:
        outcome.status, outcome.record, outcome.reason = FAILED, None, str(exc)
    outcome.provenance["served_as"] = sorted(logged.served_as)
    outcome.seconds = round(time.monotonic() - started, 1)
    try:
        log.append("agent_run", outcome.run_id, {
            "status": outcome.status, "reason": (outcome.reason or "").split(":")[0] or None, "usage": outcome.usage,
            "rejections": len(outcome.rejections), "served_as": outcome.provenance["served_as"], "record_hash": digest(outcome.record) if outcome.record else None,
            "seconds": outcome.seconds}, case_id)
        log.anchor()
    except AuditUnavailable as exc:
        outcome.status, outcome.record, outcome.reason = FAILED, None, str(exc)
    return outcome


async def _investigate(outcome: RunOutcome, case_id: int, bundle: Bundle, config: AgentConfig, client: Client,
                       model: Model, log: DecisionLog, tracer_provider: Any) -> None:

    def add_result(tool: str, args: dict[str, Any], payload: Any) -> str:
        rid = f"r{len(outcome.results) + 1}"
        text = agent_context.compact(payload)
        truncated = len(text) > config.result_cap_chars
        outcome.results[rid] = payload
        outcome.path.append({"result_id": rid, "tool": tool, "purpose": args.get("purpose"),
                             "args": {k: v for k, v in args.items() if k != "purpose"},
                             "outcome": "truncated" if truncated else "ok"})
        if truncated:
            return agent_context.data_block(rid, tool, text[: config.result_cap_chars] +
                                            f"\n[truncated: over {config.result_cap_chars} characters; narrow the request]")
        return agent_context.data_block(rid, tool, payload)

    seen: dict[str, str] = {}  # same tool and arguments -> the result ID it already returned

    async def process_tool_call(ctx, call_tool, name, args):
        key = agent_context.compact([name, {k: v for k, v in args.items() if k != "purpose"}])
        if key in seen:
            # Answered from what the model already has: the call still counts against the budget, but the server
            # isn't asked again and the model is told to use the earlier result.
            used = ctx.usage.tool_calls
            outcome.path.append({"result_id": seen[key], "tool": name, "purpose": args.get("purpose"),
                                 "args": {k: v for k, v in args.items() if k != "purpose"}, "outcome": "repeat"})
            return (f"You already have this result as {seen[key]}; it won't change. Tool calls used: {used} of "
                    f"{config.budgets.tool_calls}. If you have enough evidence, write the reasoning record now.")
        if args.get("case_id") != case_id:
            outcome.path.append({"result_id": None, "tool": name, "purpose": args.get("purpose"),
                                 "args": {k: v for k, v in args.items() if k != "purpose"}, "outcome": "refused"})
            return f"refused: this run is for case {case_id} only"
        try:
            payload = await call_tool(name, args)
        except Exception:
            outcome.path.append({"result_id": None, "tool": name, "purpose": args.get("purpose"),
                                 "args": {k: v for k, v in args.items() if k != "purpose"}, "outcome": "error"})
            raise
        block = add_result(name, args, payload)
        seen[key] = f"r{len(outcome.results)}"
        return block

    toolset = MCPToolset(client, process_tool_call=process_tool_call, tool_error_behavior="failed").filtered(
        lambda ctx, tool: "case_id" in tool.parameters_json_schema.get("required", []))  # case tools only

    async with toolset:
        try:
            case = (await client.call_tool("get_case", {"case_id": case_id,
                                                        "purpose": "read the case to investigate"})).structured_content
        except Exception as exc:
            outcome.status, outcome.reason = REFUSED, f"the server refused the case: {str(exc)[:200]}"
            return
        if case is None or case.get("status") != "open":
            outcome.status, outcome.reason = REFUSED, "the case isn't open"
            return
        if refusal := cloud_refusal(config, case):
            outcome.status, outcome.reason = REFUSED, refusal
            log.append("agent_refused", outcome.run_id, {"reason": "cloud model on a case not from a fixture"},
                       case_id)
            return
        check_ids = [f["check_id"] for f in case["findings"] if f["status"] == "open"]
        case_block = add_result("get_case", {"case_id": case_id, "purpose": "read the case to investigate"}, case)
        seen[agent_context.compact(["get_case", {"case_id": case_id}])] = "r1"
        schema = reasoning.record_schema(bundle, check_ids)
        instructions = agent_context.instructions(bundle, check_ids)
        toolsets: list[Any] = [toolset, knowledge_toolset(bundle, check_ids, config, outcome, log)]
        prompt = agent_context.case_message(case_block)
        if config.instructions_as == "user":
            instructions, prompt = None, f"{instructions}\n\n---\n\n{prompt}"

        agent = Agent(
            model,
            instructions=instructions,
            output_type=PromptedOutput(StructuredDict(schema, name="reasoning_record"),
                                       description="The reasoning record for the case.",
                                       template=agent_context.output_template(schema)),
            toolsets=toolsets,
            model_settings=model_settings(config),
            retries={"tools": config.budgets.tool_retries, "output": 1},  # one shared repair attempt
            capabilities=[Instrumentation(InstrumentationSettings(
                tracer_provider=tracer_provider, include_content=False, include_model_request_parameters=False,
                include_binary_content=False))],
        )

        @agent.output_validator
        def check(ctx, record):
            record, stripped = reasoning.strip_markdown(record)
            if stripped:
                outcome.notes.append("markdown emphasis stripped from identifier-like values before checking")
            errors = reasoning.check_record(record, schema, outcome.results, bundle)
            if errors:
                outcome.rejections.append(errors)
                raise ModelRetry("The record was rejected. Fix these and reply with the whole record as JSON "
                                 "again:\n- " + "\n- ".join(errors))
            return record

        b = config.budgets
        limits = UsageLimits(request_limit=b.requests, tool_calls_limit=b.tool_calls,
                             input_tokens_limit=b.input_tokens, output_tokens_limit=b.output_tokens)
        with capture_run_messages() as messages:
            await _run(agent, prompt, limits, b.wall_seconds, outcome)
        outcome.messages = ModelMessagesTypeAdapter.dump_python(messages, mode="json")


def cloud_refusal(config: AgentConfig, case: dict[str, Any]) -> str | None:
    """Why a cloud model may not run this case, or None. Cloud models see fixture data only until PI curation and a
    privacy decision allow more; the case's source is what the domain server reports."""
    source = (case.get("provenance") or {}).get("source") or ""
    if not source.startswith("fixture:"):
        return f"a cloud model may only run fixture cases; this case is from {source.split(':')[0] or 'an unknown source'}"
    return None


def knowledge_toolset(bundle: Bundle, check_ids: list[str], config: AgentConfig, outcome: RunOutcome,
                      log: DecisionLog) -> FunctionToolset:
    """`get_topic` serves one of the index's topics from the pinned bundle. Its answer is knowledge, not
    evidence, so it gets no result ID and never enters `outcome.results`; every call, refused or not, is on the path."""
    allowed = agent_context.fetchable_topics(bundle, check_ids)
    fetched: list[str] = []

    async def get_topic(name: str, purpose: str) -> str:  # async: runs on the loop thread that owns the log
        """Fetch one topic of this domain, named exactly as in "Other topics in this domain"."""
        def record(status: str, text: str | None = None) -> None:
            log.append("tool_call", outcome.run_id, {
                "caller": CALLER, "tool": "get_topic", "purpose": purpose, "args_hash": digest({"name": name}),
                "outcome": "ok" if status in ("ok", "repeat") else "refused", "reason": None if status == "ok" else status,
                "result_hash": digest(text) if text else None}, outcome.case_id)
            outcome.path.append({"result_id": None, "tool": "get_topic", "purpose": purpose, "args": {"name": name},
                                 "outcome": status})
        if name not in allowed:
            record("refused")
            return f"refused: {name!r} isn't in the topic index; use one of: {', '.join(allowed)}"
        if name in fetched:
            record("repeat")
            return f"You already have {name}; it is above."
        if len(fetched) >= config.max_topic_fetches:
            record("refused")
            return f"refused: this run may fetch {config.max_topic_fetches} topics and has fetched {', '.join(fetched)}"
        text = agent_context.topic_text(bundle, name)
        if len(text) > config.knowledge_cap_chars:
            record("refused")
            return f"refused: {name} is over the knowledge cap of {config.knowledge_cap_chars} characters"
        fetched.append(name)
        block = agent_context.knowledge_block(name, text)
        record("ok", block)
        return block

    return FunctionToolset([get_topic])


async def _run(agent: Agent, prompt: str, limits: UsageLimits, wall_seconds: float, outcome: RunOutcome) -> None:
    usage = RunUsage()  # filled as the run goes, so a run that fails still reports what it used
    try:
        result = await asyncio.wait_for(agent.run(prompt, usage_limits=limits, usage=usage), timeout=wall_seconds)
    except TimeoutError:
        outcome.reason = "wall-time budget reached"
    except UsageLimitExceeded as exc:
        outcome.reason = f"budget reached: {exc}"
    except ModelAPIError as exc:
        outcome.reason = f"model request failed: {str(exc)[:200]}"
    except UnexpectedModelBehavior as exc:
        outcome.reason = f"no valid record after the repair attempt: {str(exc)[:200]}"
    else:
        record = {k: v for k, v in result.output.items() if k != "investigation_path"}
        outcome.status, outcome.record = ACCEPTED, record
    finally:
        outcome.usage = {"requests": usage.requests, "tool_calls": usage.tool_calls,
                         "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}
