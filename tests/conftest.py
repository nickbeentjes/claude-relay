"""Shared fixtures. Every test runs against a throwaway data directory."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from claude_relay.app import create_app
from claude_relay.config import Settings
from claude_relay.scopes import CompartmentPolicy
from claude_relay.storage.agents import AgentRegistry
from claude_relay.tokens import TokenStore

# Generated per run: no token-shaped literal lives in the repository.
OWNER_TOKEN = secrets.token_urlsafe(32)
POLICY = CompartmentPolicy(default="main", owners=frozenset({"main", "hq"}))
SHARED_GRANTS = ["read:shared", "write:shared", "threads:list"]
START = datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC)

AppFactory = Callable[..., FastAPI]


class FakeClock:
    """A clock that only moves when a test moves it."""

    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def base_env(tmp_path: Path) -> dict[str, str]:
    return {
        "RELAY_OWNER_TOKEN": OWNER_TOKEN,
        "RELAY_DATA_DIR": str(tmp_path / "data"),
        "RELAY_OWNER_COMPARTMENTS": "main,hq",
    }


@pytest.fixture
def make_app(base_env: dict[str, str], clock: FakeClock) -> AppFactory:
    def factory(**overrides: str) -> FastAPI:
        settings = Settings.from_env({**base_env, **overrides})
        return create_app(settings, clock=clock, spawn_env={"PATH": "/usr/bin", "RELAY_X": "1"})

    return factory


@pytest.fixture
def app(make_app: AppFactory) -> FastAPI:
    return make_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def owner() -> dict[str, str]:
    return auth(OWNER_TOKEN)


@pytest.fixture
def token_store(base_env: dict[str, str], clock: FakeClock) -> TokenStore:
    """A store over the same files the app under test reads."""
    data = Path(base_env["RELAY_DATA_DIR"])
    registry = AgentRegistry(data / "agents", clock, timedelta(seconds=300))
    return TokenStore(data / "tokens.json", clock, POLICY, registry)


@pytest.fixture
def audit_file(base_env: dict[str, str]) -> Path:
    return Path(base_env["RELAY_DATA_DIR"]) / "audit.jsonl"


def issue(
    store: TokenStore,
    name: str,
    grants: list[str],
    *,
    client: bool = False,
    ttl: timedelta | None = None,
) -> dict[str, str]:
    """Issue a token and return the headers that present it."""
    return auth(store.issue(name, grants, client=client, ttl=ttl)[1])


@pytest.fixture
def guest(token_store: TokenStore) -> dict[str, str]:
    """A scoped token named ``guest-visitor`` with access to the thread ``shared`` only."""
    return issue(token_store, "guest-visitor", SHARED_GRANTS, ttl=timedelta(days=1))
