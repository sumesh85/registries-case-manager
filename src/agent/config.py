"""Agent configuration, checked before any case is run: an exact model ID and an allowlisted endpoint.

The model is Gemma 4 on Vertex AI through its OpenAI-compatible endpoint (design D2 of add-investigator-agent). The
project ID comes from the untracked `config/local.yaml` (`gcp_project`), never from the repo; the committed config
allowlists host and location.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml


class ConfigRefused(Exception):
    pass


@dataclass(frozen=True)
class ModelConfig:
    name: str
    location: str | None = None
    project: str | None = None         # from config/local.yaml
    temperature: float = 0
    seed: int = 42
    max_tokens_per_call: int = 4096
    reasoning_effort: str | None = "none"
    request_timeout_seconds: float = 300
    rate_limit_retry_seconds: float = 30  # wait before the one retry of a rate-limit refusal (HTTP 429)


@dataclass(frozen=True)
class Budgets:
    requests: int = 20
    tool_calls: int = 15
    input_tokens: int = 400_000
    output_tokens: int = 40_000
    wall_seconds: float = 2400
    tool_retries: int = 3


@dataclass(frozen=True)
class AgentConfig:
    model: ModelConfig
    budgets: Budgets
    instructions_as: str = "system"
    result_cap_chars: int = 8000
    max_topic_fetches: int = 2         # get_topic calls per run
    knowledge_cap_chars: int = 12000   # a larger topic is refused, never truncated
    cloud_allowlist: tuple[tuple[str, str], ...] = ()  # (host, location) the model may be called at


API_KEY_VARIABLES = ("GOOGLE_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY")


def vertex_host(location: str) -> str:
    return "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"


def vertex_base_url(model: ModelConfig) -> str:
    return (f"https://{vertex_host(model.location or '')}/v1/projects/{model.project}/locations/{model.location}"
            "/endpoints/openapi")


def load_config(path: Path, local: Path | None = None) -> AgentConfig:
    """`local` is the untracked config with the GCP project (default: `local.yaml` next to `path`)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    model = dict(data["model"])
    if any("key" in k.lower() for k in model):
        raise ConfigRefused("the model config holds an API key; cloud endpoints use short-lived tokens only")
    local = local or path.with_name("local.yaml")
    project = (yaml.safe_load(local.read_text(encoding="utf-8")) or {}).get("gcp_project") if local.exists() else None
    if not project:
        raise ConfigRefused(f"the model needs gcp_project in the untracked {local.name}")
    model["project"] = project
    allow = tuple((e["host"], e["location"]) for e in data.get("cloud_allowlist", []))
    config = AgentConfig(model=ModelConfig(**model), budgets=Budgets(**data.get("budgets", {})),
                         instructions_as=data.get("instructions_as", "system"),
                         result_cap_chars=data.get("result_cap_chars", 8000), cloud_allowlist=allow,
                         **{k: data[k] for k in ("max_topic_fetches", "knowledge_cap_chars")
                            if k in data})
    check_static(config)
    return config


def check_static(config: AgentConfig) -> None:
    """Refuse a moving model alias, an API key, or an endpoint off the allowlist."""
    m = config.model
    if not m.name or "latest" in m.name.lower():
        raise ConfigRefused(f"model {m.name!r} is a moving alias; name the provider's exact model ID")
    if not m.project or not m.location:
        raise ConfigRefused("a Vertex model needs a project and a location")
    if (vertex_host(m.location), m.location) not in config.cloud_allowlist:
        raise ConfigRefused(f"Vertex at {vertex_host(m.location)} ({m.location}) isn't on the cloud allowlist")
    if found := [v for v in API_KEY_VARIABLES if os.environ.get(v)]:
        raise ConfigRefused(f"an API key is set ({', '.join(found)}); cloud endpoints use short-lived tokens only")
    if config.instructions_as not in ("system", "user"):
        raise ConfigRefused("instructions_as is system or user")
    if config.max_topic_fetches < 0 or config.knowledge_cap_chars <= 0:
        raise ConfigRefused("max_topic_fetches is 0 or more and knowledge_cap_chars above 0")
