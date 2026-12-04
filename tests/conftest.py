from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from core.knowledge import load_bundle

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "domains/payments/evals/fixtures/reg11868556.json"


@pytest.fixture(scope="session")
def bundle():
    return load_bundle(REPO, "payments")


@pytest.fixture
def fixture_data() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def write_fixture(tmp_path):
    def _write(data: dict) -> Path:
        path = tmp_path / "fixture.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    return _write


@pytest.fixture
def as_of(fixture_data) -> datetime:
    return datetime.fromisoformat(fixture_data["as_of"])


@pytest.fixture
def repo_copy(tmp_path) -> Path:
    """A writable copy of the knowledge, for tests that break it on purpose."""
    root = tmp_path / "repo"
    shutil.copytree(REPO / "core", root / "core")
    shutil.copytree(REPO / "domains/payments/knowledge", root / "domains/payments/knowledge")
    shutil.copytree(REPO / "docs/schemas", root / "docs/schemas")
    shutil.copy(REPO / "domains/payments/actions.yaml", root / "domains/payments/actions.yaml")
    return root
