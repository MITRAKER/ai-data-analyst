"""Shared fixtures for all tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.datastore import DataStore

SAMPLE = Path(__file__).resolve().parents[2] / "data" / "sample_sales.csv"


@pytest.fixture
def sample_bytes() -> bytes:
    return SAMPLE.read_bytes()


@pytest.fixture
def store(sample_bytes: bytes) -> DataStore:
    """A fresh in-memory store with the sample data loaded as table `sales`."""
    fresh = DataStore(":memory:")
    _ = fresh.load_csv("sales.csv", sample_bytes)
    return fresh


@pytest.fixture(autouse=True)
def no_real_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never talk to the real API, even if a developer has a key set."""
    # Explicit blanks also prevent CLI load_dotenv() from restoring real keys
    # from a developer's root .env file after this fixture runs.
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_MODEL",
        "AGENT_EFFORT",
        "LLM_PROVIDER",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
    ):
        monkeypatch.setenv(name, "")


@pytest.fixture(autouse=True)
def no_postgres_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests choose their own Postgres settings, whatever the developer's environment holds."""
    for name in ("POSTGRES_URL", "POSTGRES_TABLES", "POSTGRES_SCHEMAS", "POSTGRES_OWNERS"):
        monkeypatch.delenv(name, raising=False)
