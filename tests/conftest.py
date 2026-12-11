"""Shared fixtures. Every test runs against a throwaway data directory."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from claude_relay.app import create_app
from claude_relay.config import Settings
from claude_relay.guests import GuestStore

OWNER_TOKEN = "owner-token-for-tests-0123456789abcdef"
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
    return {"RELAY_OWNER_TOKEN": OWNER_TOKEN, "RELAY_DATA_DIR": str(tmp_path / "data")}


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
def guest_store(base_env: dict[str, str], clock: FakeClock) -> GuestStore:
    return GuestStore(Path(base_env["RELAY_DATA_DIR"]) / "guests.json", clock)


@pytest.fixture
def guest(guest_store: GuestStore) -> dict[str, str]:
    """A guest named ``visitor`` with access to the thread ``shared`` only."""
    return auth(guest_store.add("visitor", ["shared"], timedelta(days=1)))
