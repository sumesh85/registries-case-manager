"""The core must stay free of domain packs and cloud SDKs (docs/design.md: portability)."""

from __future__ import annotations

import ast

from tests.conftest import REPO

# Core is plain Python: no domain pack, the agent or CLI packages, cloud SDK, MCP SDK or agent framework (docs/design.md, Platform).
FORBIDDEN = ("payments", "agent", "cli", "google", "azure", "boto3", "botocore", "openai", "anthropic", "mcp", "mcp_types",
             "fastmcp", "pydantic_ai")


def test_core_imports_no_domain_or_cloud_sdk():
    offenders = []
    for path in (REPO / "src/core").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            offenders += [f"{path.name}: {n}" for n in names if n.split(".")[0] in FORBIDDEN]
    assert offenders == []
