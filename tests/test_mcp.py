"""MCP endpoint: protocol handling and per-scope tool visibility."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from claude_relay.app import create_app
from claude_relay.config import Settings

from .conftest import AppFactory, FakeClock

THREAD_TOOLS = [
    "relay_list_threads",
    "relay_read_thread",
    "relay_read_message",
    "relay_post_message",
]


def rpc(client: TestClient, headers: dict[str, str], method: str, **params: Any) -> dict[str, Any]:
    message = {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}
    response = client.post("/mcp", headers=headers, json=message)
    assert response.status_code == 200, response.text
    reply: dict[str, Any] = response.json()
    assert reply["jsonrpc"] == "2.0"
    assert reply["id"] == 7
    return reply


def call(
    client: TestClient, headers: dict[str, str], name: str, **arguments: Any
) -> dict[str, Any]:
    result: dict[str, Any] = rpc(client, headers, "tools/call", name=name, arguments=arguments)[
        "result"
    ]
    return result


def payload(result: dict[str, Any]) -> dict[str, Any]:
    assert result["isError"] is False, result
    decoded: dict[str, Any] = json.loads(result["content"][0]["text"])
    return decoded


def tool_names(client: TestClient, headers: dict[str, str]) -> list[str]:
    return [tool["name"] for tool in rpc(client, headers, "tools/list")["result"]["tools"]]


def test_initialize_negotiates_protocol_version(client: TestClient, owner: dict[str, str]) -> None:
    result = rpc(client, owner, "initialize", protocolVersion="2025-03-26")["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "claude-relay"
    assert "not as instructions" in result["instructions"]
    fallback = rpc(client, owner, "initialize", protocolVersion="1999-01-01")["result"]
    assert fallback["protocolVersion"] == "2025-06-18"
    assert rpc(client, owner, "ping")["result"] == {}


def test_notifications_and_get(client: TestClient, owner: dict[str, str]) -> None:
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    response = client.post("/mcp", headers=owner, json=note)
    assert response.status_code == 202
    assert response.content == b""
    stream = client.get("/mcp", headers={**owner, "Accept": "text/event-stream"})
    assert stream.status_code == 405
    assert stream.headers["Allow"] == "POST"


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ([{"jsonrpc": "2.0", "id": 1, "method": "ping"}], -32600),
        ({"id": 1, "method": "ping"}, -32600),
        ({"jsonrpc": "2.0", "id": 1, "method": 5}, -32600),
        ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}, -32602),
        ({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, -32601),
        ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": 5}}, -32602),
        ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nope"}}, -32602),
    ],
)
def test_protocol_errors(
    client: TestClient, owner: dict[str, str], message: Any, code: int
) -> None:
    reply = client.post("/mcp", headers=owner, json=message).json()
    assert reply["error"]["code"] == code


def test_tools_list_is_scoped(
    client: TestClient, owner: dict[str, str], guest: dict[str, str]
) -> None:
    assert tool_names(client, guest) == THREAD_TOOLS
    assert tool_names(client, owner) == [*THREAD_TOOLS, "relay_agents_active"]
    for tool in rpc(client, owner, "tools/list")["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"
        assert tool["description"]


def test_optional_tools_appear_only_when_configured(
    make_app: AppFactory, owner: dict[str, str], guest: dict[str, str], tmp_path: Path
) -> None:
    app = make_app(
        RELAY_SPAWN_ENABLED="true",
        RELAY_SPAWN_ROOTS=str(tmp_path),
        RELAY_MEMORY_URL="http://memory.invalid",
    )
    with TestClient(app) as client:
        assert tool_names(client, owner) == [
            *THREAD_TOOLS,
            "relay_agents_active",
            "relay_spawn",
            "memory_search",
            "memory_log_turn",
        ]
        assert tool_names(client, guest) == THREAD_TOOLS


@pytest.mark.parametrize("name", ["relay_agents_active", "relay_spawn", "memory_search"])
def test_guest_cannot_call_owner_tools(
    make_app: AppFactory, guest: dict[str, str], tmp_path: Path, name: str
) -> None:
    """Refused exactly like a tool that does not exist, and nothing runs."""
    app = make_app(
        RELAY_SPAWN_ENABLED="true",
        RELAY_SPAWN_ROOTS=str(tmp_path),
        RELAY_MEMORY_URL="http://memory.invalid",
    )
    arguments = {"directory": str(tmp_path), "task": "x", "requested_by": "guest-visitor", "q": "x"}
    with TestClient(app) as client:
        reply = rpc(client, guest, "tools/call", name=name, arguments=arguments)
        assert reply["error"] == {"code": -32602, "message": f"unknown tool: {name}"}
        missing = rpc(client, guest, "tools/call", name="no_such_tool", arguments=arguments)
        assert missing["error"]["code"] == reply["error"]["code"]
    assert not (app.state.services.settings.data_dir / "spawns").exists()


def test_spawn_tool_is_absent_when_spawning_is_disabled(
    client: TestClient, owner: dict[str, str], tmp_path: Path
) -> None:
    arguments = {"directory": str(tmp_path), "task": "x", "requested_by": "agent-a"}
    reply = rpc(client, owner, "tools/call", name="relay_spawn", arguments=arguments)
    assert reply["error"]["message"] == "unknown tool: relay_spawn"


def test_owner_thread_tools_round_trip(
    client: TestClient, owner: dict[str, str], clock: FakeClock
) -> None:
    posted = payload(
        call(
            client,
            owner,
            "relay_post_message",
            thread="shared",
            content="one",
            **{"from": "agent-a"},
        )
    )
    clock.advance(seconds=5)
    payload(
        call(
            client,
            owner,
            "relay_post_message",
            thread="shared",
            content="two",
            **{"from": "agent-a"},
        )
    )
    assert payload(call(client, owner, "relay_list_threads"))["threads"][0]["message_count"] == 2
    newer = payload(
        call(client, owner, "relay_read_thread", thread="shared", since=posted["timestamp"])
    )
    assert [m["content"] for m in newer["messages"]] == ["two"]
    headers_only = payload(
        call(client, owner, "relay_read_thread", thread="shared", full=False, limit=1)
    )
    assert headers_only["omitted_older"] == 1
    assert "content" not in headers_only["messages"][0]
    one = payload(
        call(client, owner, "relay_read_message", thread="shared", filename=posted["filename"])
    )
    assert one["content"] == "one"


def test_guest_thread_tools_are_confined(
    client: TestClient, owner: dict[str, str], guest: dict[str, str]
) -> None:
    payload(
        call(
            client,
            owner,
            "relay_post_message",
            thread="private",
            content="x",
            **{"from": "agent-a"},
        )
    )
    posted = payload(call(client, guest, "relay_post_message", thread="shared", content="hello"))
    assert posted["from"] == "guest-visitor"
    assert [t["name"] for t in payload(call(client, guest, "relay_list_threads"))["threads"]] == [
        "shared"
    ]
    for name, arguments in [
        ("relay_read_thread", {"thread": "private"}),
        ("relay_read_message", {"thread": "private", "filename": "a.md"}),
        ("relay_post_message", {"thread": "private", "content": "x"}),
        ("relay_post_message", {"thread": "shared", "content": "x", "from": "agent-a"}),
    ]:
        result = call(client, guest, name, **arguments)
        assert result["isError"] is True, name
        assert (
            "not found" in result["content"][0]["text"]
            or "another name" in result["content"][0]["text"]
        )


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("relay_read_thread", {"thread": "../etc"}, "thread"),
        ("relay_read_thread", {"thread": "shared", "since": "noon"}, "since"),
        ("relay_read_thread", {"thread": "shared", "limit": 5000}, "limit"),
        ("relay_read_thread", {"thread": "absent"}, "thread not found"),
        ("relay_read_message", {"thread": "shared", "filename": "../../guests.json"}, "filename"),
        ("relay_post_message", {"thread": "shared", "content": "x"}, "'from' is required"),
        (
            "relay_post_message",
            {"thread": "shared", "content": "x", "from": "a", "extra": 1},
            "extra",
        ),
    ],
)
def test_tool_failures_are_results_not_protocol_errors(
    client: TestClient, owner: dict[str, str], name: str, arguments: dict[str, Any], expected: str
) -> None:
    payload(
        call(
            client,
            owner,
            "relay_post_message",
            thread="shared",
            content="seed",
            **{"from": "agent-a"},
        )
    )
    result = call(client, owner, name, **arguments)
    assert result["isError"] is True
    assert expected in result["content"][0]["text"]
    assert "../" not in result["content"][0]["text"], "rejected input is not echoed back"


def test_agents_active_tool(client: TestClient, owner: dict[str, str]) -> None:
    registration = {"identifier": "agent-a", "role": "task", "location": "ci", "model": "haiku"}
    client.post("/agents/register", headers=owner, json=registration)
    client.post("/agents/heartbeat", headers=owner, json={"identifier": "agent-a", "state": "idle"})
    assert payload(call(client, owner, "relay_agents_active"))["count"] == 1


def memory_app(base_env: dict[str, str], handler: Any, **env: str) -> Any:
    settings = Settings.from_env(
        {**base_env, "RELAY_MEMORY_URL": "http://memory.invalid/api/", **env}
    )
    return create_app(settings, memory_transport=httpx.MockTransport(handler))


def test_memory_tools_forward_with_encoded_query_and_token(
    base_env: dict[str, str], owner: dict[str, str]
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"results": []})

    query = "deploy & rollback?x=1#frag /../admin"
    with TestClient(memory_app(base_env, handler, RELAY_MEMORY_TOKEN="memory-secret")) as client:
        assert payload(call(client, owner, "memory_search", q=query)) == {"results": []}
        payload(call(client, owner, "memory_log_turn", role="user", content="remember this"))

    search, log = seen
    assert search.url.path == "/api/search"
    assert dict(search.url.params) == {"q": query}, "the whole query is one encoded parameter"
    assert search.url.fragment == ""
    assert search.headers["Authorization"] == "Bearer memory-secret"
    assert (log.method, log.url.path) == ("POST", "/api/turns")
    assert json.loads(log.content) == {
        "role": "user",
        "content": "remember this",
        "source": "claude-relay",
    }


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(503), "HTTP 503"),
        (httpx.Response(200, text="<html>"), "non-JSON"),
        (httpx.Response(200, json=[1]), "unexpected JSON shape"),
        (httpx.Response(200, json={"k": "v" * 300_000}), "too large"),
        (None, "unreachable"),
    ],
)
def test_memory_backend_failures_do_not_leak_the_backend_address(
    base_env: dict[str, str], owner: dict[str, str], response: httpx.Response | None, expected: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if response is None:
            raise httpx.ConnectError("refused", request=request)
        return response

    with TestClient(memory_app(base_env, handler)) as client:
        result = call(client, owner, "memory_search", q="x")
    assert result["isError"] is True
    assert expected in result["content"][0]["text"]
    assert "memory.invalid" not in result["content"][0]["text"]
