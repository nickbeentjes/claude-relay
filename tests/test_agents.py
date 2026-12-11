"""Agent registry and the active window."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from claude_relay.timeutil import parse_timestamp

from .conftest import START, AppFactory, FakeClock

REGISTRATION = {
    "identifier": "agent-a",
    "role": "project",
    "location": "build-host",
    "model": "sonnet",
    "capabilities": ["shell"],
}


def register(client: TestClient, owner: dict[str, str], identifier: str = "agent-a") -> None:
    body = {**REGISTRATION, "identifier": identifier}
    assert client.post("/agents/register", headers=owner, json=body).status_code == 200


def beat(client: TestClient, owner: dict[str, str], identifier: str = "agent-a") -> None:
    body = {"identifier": identifier, "state": "working", "current_task": "running tests"}
    assert client.post("/agents/heartbeat", headers=owner, json=body).status_code == 200


def active(client: TestClient, owner: dict[str, str]) -> list[str]:
    response = client.get("/agents", headers=owner, params={"active": "true"})
    return [agent["identifier"] for agent in response.json()["agents"]]


def write_legacy_record(data_dir: str, identifier: str, last_heartbeat: str) -> None:
    """A record as an older deployment would have left it: local-offset timestamps."""
    record = {
        **REGISTRATION,
        "identifier": identifier,
        "first_seen": last_heartbeat,
        "last_seen": last_heartbeat,
        "last_heartbeat": last_heartbeat,
        "state": "working",
    }
    agents_dir = Path(data_dir) / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / f"{identifier}.json").write_text(json.dumps(record))


def original_is_active(last_heartbeat: str, now: datetime) -> bool:
    """The original check, reproduced: an ISO string compared with a UTC ISO string."""
    cutoff = (now - timedelta(minutes=5)).isoformat()
    return last_heartbeat >= cutoff


# now = 2026-03-01T00:00:00Z. Each case: (identifier, heartbeat as stored, really active?)
TIMEZONE_CASES = [
    ("stale-east", "2026-03-01T10:50:00+11:00", False),  # 10 minutes ago, UTC+11
    ("fresh-west", "2026-02-28T15:59:00-08:00", True),  # 1 minute ago, UTC-8
    ("fresh-east", "2026-03-01T10:59:00+11:00", True),  # 1 minute ago, UTC+11
    ("stale-utc", "2026-02-28T23:50:00+00:00", False),  # 10 minutes ago, UTC
]


def test_active_window_is_correct_across_timezones(
    client: TestClient, owner: dict[str, str], base_env: dict[str, str]
) -> None:
    for identifier, heartbeat, _ in TIMEZONE_CASES:
        write_legacy_record(base_env["RELAY_DATA_DIR"], identifier, heartbeat)
    expected = sorted(identifier for identifier, _, is_active in TIMEZONE_CASES if is_active)
    assert sorted(active(client, owner)) == expected


def test_original_string_comparison_gets_these_cases_wrong() -> None:
    """Documents the defect: the same inputs, run through the original logic."""
    verdicts = {
        identifier: original_is_active(heartbeat, START)
        for identifier, heartbeat, _ in TIMEZONE_CASES
    }
    truth = {identifier: is_active for identifier, _, is_active in TIMEZONE_CASES}
    assert verdicts["stale-east"] is True, "a stale agent east of UTC is reported active"
    assert verdicts["fresh-west"] is False, "a live agent west of UTC is never reported"
    assert verdicts != truth


def test_heartbeat_ages_out_of_the_window(
    client: TestClient, owner: dict[str, str], clock: FakeClock
) -> None:
    register(client, owner)
    assert active(client, owner) == [], "registered but no heartbeat yet"
    beat(client, owner)
    clock.advance(minutes=5)
    assert active(client, owner) == ["agent-a"], "the boundary is inclusive"
    clock.advance(seconds=1)
    assert active(client, owner) == []
    assert client.get("/agents", headers=owner).json()["count"] == 1


def test_active_window_is_configurable(
    make_app: AppFactory, owner: dict[str, str], clock: FakeClock
) -> None:
    with TestClient(make_app(RELAY_ACTIVE_WINDOW_SECONDS="30")) as client:
        register(client, owner)
        beat(client, owner)
        clock.advance(seconds=31)
        assert active(client, owner) == []


def test_register_preserves_first_seen_and_state(
    client: TestClient, owner: dict[str, str], clock: FakeClock
) -> None:
    register(client, owner)
    beat(client, owner)
    clock.advance(hours=1)
    register(client, owner)
    record = client.get("/agents/agent-a", headers=owner).json()
    assert parse_timestamp(record["first_seen"]) == START
    assert parse_timestamp(record["last_seen"]) == START + timedelta(hours=1)
    assert record["state"] == "working"
    assert record["current_task"] == "running tests"
    assert record["last_heartbeat"].endswith(("Z", "+00:00"))


def test_heartbeat_requires_registration(client: TestClient, owner: dict[str, str]) -> None:
    body = {"identifier": "ghost", "state": "idle"}
    assert client.post("/agents/heartbeat", headers=owner, json=body).status_code == 404
    assert client.get("/agents/ghost", headers=owner).status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        {"state": "sleeping"},
        {"percent_complete": 150},
        {"current_task": "line one\nline two"},
        {"identifier": "../agent"},
        {"unknown": "field"},
    ],
)
def test_heartbeat_input_is_validated(
    client: TestClient, owner: dict[str, str], change: dict[str, object]
) -> None:
    register(client, owner)
    body = {"identifier": "agent-a", "state": "idle", **change}
    assert client.post("/agents/heartbeat", headers=owner, json=body).status_code == 422


@pytest.mark.parametrize("identifier", ["..", "a%2Fb", ".json", "x" * 65])
def test_agent_identifier_traversal_is_rejected(
    client: TestClient, owner: dict[str, str], identifier: str
) -> None:
    assert client.get(f"/agents/{identifier}", headers=owner).status_code in (404, 422)


def test_corrupt_record_is_skipped_not_fatal(
    client: TestClient, owner: dict[str, str], base_env: dict[str, str]
) -> None:
    register(client, owner)
    (Path(base_env["RELAY_DATA_DIR"]) / "agents" / "broken.json").write_text("{not json")
    write_legacy_record(base_env["RELAY_DATA_DIR"], "naive", "2026-03-01T00:00:00")
    listing = client.get("/agents", headers=owner).json()
    assert [agent["identifier"] for agent in listing["agents"]] == ["agent-a"]
