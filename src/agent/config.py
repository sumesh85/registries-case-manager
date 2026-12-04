"""Agent configuration, checked before any case is run: a pinned model and an allowlisted endpoint.

Two servers: `ollama` (local, weights digest checked) and `vertex` (Gemma 4 on Vertex AI through its
OpenAI-compatible endpoint, design D2 of add-investigator-agent). The Vertex project ID comes from the untracked
`config/local.yaml` (`gcp_project`), never from the repo; the committed config allowlists host and location.
"""

from __future__ import annotations

import ipaddress
import json
import os
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import yaml


class ConfigRefused(Exception):
    pass


@dataclass(frozen=True)
class ModelConfig:
    name: str
    digest: str = ""                   # sha256 of the weights; ollama only (Vertex publishes no version)
    base_url: str = ""                 # ollama; for vertex it is built from project and location
    server: str = "ollama"             # ollama | vertex
    location: str | None = None        # vertex
    project: str | None = None         # vertex, from config/local.yaml
    temperature: float = 0
    seed: int = 42
    max_tokens_per_call: int = 4096
    reasoning_effort: str | None = "none"
    request_timeout_seconds: float = 300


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
    cloud_allowlist: tuple[tuple[str, str], ...] = ()  # (host, location) a cloud model may be called at


CLOUD_SERVERS = {"vertex"}
API_KEY_VARIABLES = ("GOOGLE_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY")


def vertex_host(location: str) -> str:
    return "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"


def vertex_base_url(model: ModelConfig) -> str:
    return (f"https://{vertex_host(model.location or '')}/v1/projects/{model.project}/locations/{model.location}"
            "/endpoints/openapi")


def is_cloud(model: ModelConfig) -> bool:
    return model.server in CLOUD_SERVERS


def load_config(path: Path, local: Path | None = None) -> AgentConfig:
    """`local` is the untracked config with the GCP project (default: `local.yaml` next to `path`)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    model = dict(data["model"])
    if any("key" in k.lower() for k in model):
        raise ConfigRefused("the model config holds an API key; cloud endpoints use short-lived tokens only")
    if model.get("server") in CLOUD_SERVERS:
        local = local or path.with_name("local.yaml")
        project = (yaml.safe_load(local.read_text(encoding="utf-8")) or {}).get("gcp_project") if local.exists() else None
        if not project:
            raise ConfigRefused(f"a cloud model needs gcp_project in the untracked {local.name}")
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
    """Refuse a moving model alias, an unpinned local model, an API key, or an endpoint off the allowlist."""
    m = config.model
    if m.server == "ollama":
        _check_ollama(m)
    elif m.server == "vertex":
        _check_vertex(m, config.cloud_allowlist)
    else:
        raise ConfigRefused(f"unknown model server {m.server!r}")
    if config.instructions_as not in ("system", "user"):
        raise ConfigRefused("instructions_as is system or user")
    if config.max_topic_fetches < 0 or config.knowledge_cap_chars <= 0:
        raise ConfigRefused("max_topic_fetches is 0 or more and knowledge_cap_chars above 0")


def _check_ollama(m: ModelConfig) -> None:
    if not m.digest or len(m.digest) != 64 or any(ch not in "0123456789abcdef" for ch in m.digest):
        raise ConfigRefused("the model needs a pinned sha256 weights digest")
    if ":" not in m.name or m.name.endswith(":latest"):
        raise ConfigRefused(f"model {m.name!r} is a moving alias; name an exact tag")
    host = urlparse(m.base_url).hostname or ""
    if host != "localhost":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise ConfigRefused(f"endpoint {host!r} isn't localhost or a private address") from None
        if not (ip.is_loopback or ip.is_private):
            raise ConfigRefused(f"endpoint {host!r} isn't localhost or a private address")


def _check_vertex(m: ModelConfig, allowlist: tuple[tuple[str, str], ...]) -> None:
    if not m.name or "latest" in m.name.lower():
        raise ConfigRefused(f"model {m.name!r} is a moving alias; name the provider's exact model ID")
    if not m.project or not m.location:
        raise ConfigRefused("a Vertex model needs a project and a location")
    if (vertex_host(m.location), m.location) not in allowlist:
        raise ConfigRefused(f"Vertex at {vertex_host(m.location)} ({m.location}) isn't on the cloud allowlist")
    if found := [v for v in API_KEY_VARIABLES if os.environ.get(v)]:
        raise ConfigRefused(f"an API key is set ({', '.join(found)}); cloud endpoints use short-lived tokens only")


def check_served_digest(model: ModelConfig) -> None:
    """Ask the Ollama server which weights it holds under the model's name; refuse a mismatch. A provider-hosted
    model has no digest to check: each response's model name is recorded instead."""
    if model.server != "ollama":
        return
    root = model.base_url.removesuffix("/").removesuffix("/v1")
    with urllib.request.urlopen(f"{root}/api/tags", timeout=10) as r:
        served = {m["name"]: m["digest"] for m in json.load(r)["models"]}
    if served.get(model.name) != model.digest:
        raise ConfigRefused(f"{model.name} on the server doesn't have the pinned digest")
