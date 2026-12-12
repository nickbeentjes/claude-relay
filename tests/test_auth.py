"""Authentication and scope enforcement on every route."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from claude_relay.auth import Authenticator, Scope
from claude_relay.tokens import TokenStore

from .conftest import OWNER_TOKEN, SHARED_GRANTS, FakeClock, auth, issue

# Written by hand on purpose: this table is the specification, and the test
# below fails if the application gains a route that is not listed here.
EXPECTED_SCOPES = {
    ("GET", "/health"): "open",
    ("GET", "/whoami"): "any",
    ("GET", "/threads"): "any",
    ("GET", "/threads/{thread}/messages"): "any",
    ("GET", "/threads/{thread}/messages/{filename}"): "any",
    ("POST", "/threads/{thread}/messages"): "any",
    ("POST", "/mcp"): "any",
    ("GET", "/mcp"): "any",
    ("POST", "/agents/register"): "any",
    ("POST", "/agents/heartbeat"): "any",
    ("GET", "/agents"): "any",
    ("GET", "/agents/{identifier}"): "any",
    ("POST", "/transcript/turns"): "owner",
    ("GET", "/transcript/turns"): "owner",
    ("GET", "/transcript/summary"): "owner",
    ("POST", "/questions"): "owner",
    ("GET", "/questions"): "owner",
    ("POST", "/questions/{question_id}/answer"): "owner",
    ("POST", "/ideas"): "owner",
    ("GET", "/ideas"): "owner",
    ("POST", "/spawns"): "owner",
    ("GET", "/spawns"): "owner",
    ("GET", "/spawns/{handle}"): "owner",
    ("GET", "/spawns/{handle}/log"): "owner",
    ("GET", "/sync"): "owner",
}
PATH_VALUES = {
    "{thread}": "shared",
    "{filename}": "a.md",
    "{identifier}": "agent-a",
    "{question_id}": "q1",
    "{handle}": "spawn-1",
}
PROTECTED = [key for key, scope in EXPECTED_SCOPES.items() if scope != "open"]
OWNER_ONLY = [key for key, scope in EXPECTED_SCOPES.items() if scope == "owner"]


def _url(template: str) -> str:
    for placeholder, value in PATH_VALUES.items():
        template = template.replace(placeholder, value)
    return template


def _call(client: TestClient, method: str, path: str, headers: dict[str, str]) -> int:
    body: dict[str, str] | None = {} if method == "POST" else None
    return client.request(method, _url(path), headers=headers, json=body).status_code


def test_route_table_matches_the_application(app: FastAPI) -> None:
    # The OpenAPI document is not served, but it can still be generated and
    # is the framework's own list of every registered operation.
    actual = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }
    assert actual == set(EXPECTED_SCOPES)


def test_health_is_open_and_reveals_no_configuration(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert set(response.json()) == {"status", "service", "version"}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_documentation_routes_are_not_served(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_protected_route_rejects_missing_and_wrong_credentials(
    client: TestClient, method: str, path: str
) -> None:
    assert _call(client, method, path, {}) == 401
    assert _call(client, method, path, auth("wrong-token")) == 401
    assert _call(client, method, path, {"Authorization": f"Basic {OWNER_TOKEN}"}) == 401
    assert _call(client, method, path, {"Authorization": OWNER_TOKEN}) == 401


@pytest.mark.parametrize(("method", "path"), OWNER_ONLY)
def test_owner_route_rejects_guest_token(
    client: TestClient, guest: dict[str, str], method: str, path: str
) -> None:
    assert _call(client, method, path, guest) == 403


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_owner_token_passes_authentication_everywhere(
    client: TestClient, owner: dict[str, str], method: str, path: str
) -> None:
    assert _call(client, method, path, owner) not in (401, 403)


def test_unauthenticated_response_carries_challenge(client: TestClient) -> None:
    response = client.get("/threads")
    assert response.headers["WWW-Authenticate"].startswith("Bearer")


def test_whoami_reports_scope(
    client: TestClient, owner: dict[str, str], guest: dict[str, str]
) -> None:
    assert client.get("/whoami", headers=owner).json() == {
        "scope": "owner",
        "name": "owner",
        "token_id": "owner",
        "client": False,
        "grants": "*",
    }
    mine = client.get("/whoami", headers=guest).json()
    assert mine["token_id"].startswith("tok_")
    assert mine == {
        "scope": "token",
        "name": "guest-visitor",
        "token_id": mine["token_id"],
        "client": False,
        "grants": sorted(SHARED_GRANTS),
    }


def test_token_comparison_is_constant_time(
    token_store: TokenStore, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every candidate is compared with hmac.compare_digest, never with ``==``."""
    import hmac

    _, token = token_store.issue("visitor", SHARED_GRANTS, client=False, ttl=None)
    token_store.issue("other", SHARED_GRANTS, client=False, ttl=None)
    compared: list[tuple[str, str]] = []
    real = hmac.compare_digest

    def recording(a: str, b: str) -> bool:
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr("claude_relay.auth.hmac.compare_digest", recording)
    authenticator = Authenticator(OWNER_TOKEN, token_store, clock)
    assert authenticator.authenticate("nope") is None
    assert len(compared) == 3, "owner digest and both token digests are all compared"
    assert all(len(a) == len(b) == 64 for a, b in compared), "fixed-length digests only"
    principal = authenticator.authenticate(token)
    assert principal is not None
    assert principal.scope is Scope.TOKEN


def test_guest_token_expires(client: TestClient, token_store: TokenStore, clock: FakeClock) -> None:
    headers = issue(token_store, "brief", SHARED_GRANTS, ttl=timedelta(hours=1))
    assert client.get("/whoami", headers=headers).status_code == 200
    clock.advance(hours=1)
    assert client.get("/whoami", headers=headers).status_code == 401


def test_revoked_guest_is_rejected_without_restart(
    client: TestClient, token_store: TokenStore, guest: dict[str, str]
) -> None:
    assert client.get("/whoami", headers=guest).status_code == 200
    assert [r.name for r in token_store.revoke("guest-visitor")] == ["guest-visitor"]
    assert client.get("/whoami", headers=guest).status_code == 401


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"version": 2, "tokens": []}',
        '{"version": 1, "tokens": {}}',
        '{"version": 1, "tokens": [{"name": "x"}]}',
    ],
)
def test_corrupt_guest_store_fails_closed(
    client: TestClient, token_store: TokenStore, guest: dict[str, str], content: str
) -> None:
    token_store._path.write_text(content)
    assert client.get("/whoami", headers=guest).status_code == 401
    assert client.get("/whoami", headers=auth(OWNER_TOKEN)).status_code == 200


def test_token_store_keeps_only_a_digest(token_store: TokenStore) -> None:
    _, token = token_store.issue("visitor", SHARED_GRANTS, client=False, ttl=None)
    assert token.startswith("crt_")
    stored = token_store._path.read_text()
    assert token not in stored
    assert token.removeprefix("crt_") not in stored
    assert token_store._path.stat().st_mode & 0o077 == 0
