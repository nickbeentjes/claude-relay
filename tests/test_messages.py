"""Threads and messages: collisions, the ``since`` filter, traversal, limits, guest scoping."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from claude_relay.errors import InvalidInputError, RelayError
from claude_relay.storage.messages import MessageStore
from claude_relay.validation import resolve_inside

from .conftest import AppFactory, FakeClock


def post(client: TestClient, headers: dict[str, str], thread: str = "shared", **body: str) -> dict:  # type: ignore[type-arg]
    payload = {"from": "agent-a", "content": "hello", **body}
    response = client.post(f"/threads/{thread}/messages", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()  # type: ignore[no-any-return]


def test_post_then_read_round_trip(client: TestClient, owner: dict[str, str]) -> None:
    first = post(client, owner, content="Build is green on main.", to="agent-b")
    reply = post(client, owner, content="Thanks.", in_reply_to=first["filename"])
    fetched = client.get(f"/threads/shared/messages/{first['filename']}", headers=owner).json()
    assert fetched["content"] == "Build is green on main."
    assert fetched["from"] == "agent-a"
    assert fetched["to"] == "agent-b"
    assert fetched["timestamp"] == "2026-03-01T00:00:00.000000+00:00"
    assert reply["in_reply_to"] == first["filename"]
    threads = client.get("/threads", headers=owner).json()["threads"]
    assert [(t["name"], t["message_count"]) for t in threads] == [("shared", 2)]


def test_same_sender_same_instant_does_not_overwrite(
    client: TestClient, owner: dict[str, str]
) -> None:
    """The clock is frozen, so both posts carry the identical timestamp."""
    first = post(client, owner, content="first")
    second = post(client, owner, content="second")
    assert first["timestamp"] == second["timestamp"]
    assert first["filename"] != second["filename"]
    listing = client.get("/threads/shared/messages", headers=owner).json()
    assert sorted(m["content"] for m in listing["messages"]) == ["first", "second"]


def test_filename_collision_retries_and_never_replaces(tmp_path: Path, clock: FakeClock) -> None:
    suffixes = iter(["aaaaaa", "aaaaaa", "bbbbbb"])
    store = MessageStore(tmp_path, clock, 1000, suffix_factory=lambda: next(suffixes))
    first = store.post(thread="shared", sender="agent-a", recipient="*", body="first")
    second = store.post(thread="shared", sender="agent-a", recipient="*", body="second")
    assert first.filename.endswith("-aaaaaa.md")
    assert second.filename.endswith("-bbbbbb.md")
    assert store.read("shared", first.filename).body == "first"


def test_post_gives_up_rather_than_overwrite(tmp_path: Path, clock: FakeClock) -> None:
    store = MessageStore(tmp_path, clock, 1000, suffix_factory=lambda: "aaaaaa")
    store.post(thread="shared", sender="agent-a", recipient="*", body="first")
    with pytest.raises(RelayError, match="unique"):
        store.post(thread="shared", sender="agent-a", recipient="*", body="second")
    assert len(list((tmp_path / "shared").glob("*.md"))) == 1


def test_since_compares_instants_not_strings(client: TestClient, owner: dict[str, str]) -> None:
    """Fails on the original, which compared a UTC string against the caller's string.

    The message is posted at 00:00 UTC. ``since`` is 23:30 UTC the previous day,
    written with a +11:00 offset. As strings, "2026-03-01T00:00" sorts before
    "2026-03-01T10:30", so the original filter dropped the message.
    """
    post(client, owner, content="after the cut-off")
    params = {"since": "2026-03-01T10:30:00+11:00"}
    listing = client.get("/threads/shared/messages", headers=owner, params=params).json()
    assert [m["content"] for m in listing["messages"]] == ["after the cut-off"]

    later = {"since": "2026-02-28T16:30:00-08:00"}  # 00:30 UTC, after the message
    assert client.get("/threads/shared/messages", headers=owner, params=later).json()["count"] == 0


def test_since_is_exclusive_and_supports_polling(
    client: TestClient, owner: dict[str, str], clock: FakeClock
) -> None:
    seen = post(client, owner, content="one")
    clock.advance(seconds=1)
    post(client, owner, content="two")
    listing = client.get(
        "/threads/shared/messages", headers=owner, params={"since": seen["timestamp"]}
    ).json()
    assert [m["content"] for m in listing["messages"]] == ["two"]


def test_since_with_unescaped_plus_in_query_string(
    client: TestClient, owner: dict[str, str]
) -> None:
    post(client, owner)
    response = client.get("/threads/shared/messages?since=2026-02-28T23:00:00+00:00", headers=owner)
    assert response.status_code == 200
    assert response.json()["count"] == 1


@pytest.mark.parametrize("since", ["yesterday", "2026-03-01T00:00:00"])
def test_since_rejects_malformed_and_naive_values(
    client: TestClient, owner: dict[str, str], since: str
) -> None:
    post(client, owner)
    response = client.get("/threads/shared/messages", headers=owner, params={"since": since})
    assert response.status_code == 400


def test_sender_filter_limit_and_headers_only(
    client: TestClient, owner: dict[str, str], clock: FakeClock
) -> None:
    for index in range(3):
        post(client, owner, content=f"a{index}")
        clock.advance(seconds=1)
    post(client, owner, content="b0", **{"from": "agent-b"})
    params = {"from": "agent-a", "limit": "2", "full": "false"}
    listing = client.get("/threads/shared/messages", headers=owner, params=params).json()
    assert listing["count"] == 2
    assert listing["omitted_older"] == 1
    assert all(m["from"] == "agent-a" and "content" not in m for m in listing["messages"])


@pytest.mark.parametrize(
    "thread", ["..", ".", "%2e%2e", ".hidden", "a%2Fb", "a b", "-lead", "x" * 65, "..%2F..%2Fetc"]
)
def test_thread_name_traversal_is_rejected(
    client: TestClient, owner: dict[str, str], thread: str, base_env: dict[str, str]
) -> None:
    data_dir = Path(base_env["RELAY_DATA_DIR"])
    before = sorted(p.name for p in data_dir.rglob("*"))
    posted = client.post(
        f"/threads/{thread}/messages", headers=owner, json={"from": "agent-a", "content": "x"}
    )
    listed = client.get(f"/threads/{thread}/messages", headers=owner)
    assert posted.status_code in (404, 422)
    assert listed.status_code in (404, 422)
    assert sorted(p.name for p in data_dir.rglob("*")) == before, "nothing was written"


@pytest.mark.parametrize(
    "filename", ["..", "*.md", "..%2Fguests.json", ".hidden.md", "note.txt", "a%2F..%2Fb.md"]
)
def test_message_filename_traversal_is_rejected(
    client: TestClient, owner: dict[str, str], filename: str
) -> None:
    post(client, owner)
    response = client.get(f"/threads/shared/messages/{filename}", headers=owner)
    assert response.status_code in (404, 422)


@pytest.mark.parametrize("sender", ["../x", "a/b", "", "bad name", "x\ny"])
def test_sender_and_recipient_are_validated(
    client: TestClient, owner: dict[str, str], sender: str
) -> None:
    for body in ({"from": sender, "content": "x"}, {"from": "a", "to": sender, "content": "x"}):
        response = client.post("/threads/shared/messages", headers=owner, json=body)
        assert response.status_code in (400, 422)


def test_store_validates_names_without_the_http_layer(tmp_path: Path, clock: FakeClock) -> None:
    store = MessageStore(tmp_path, clock, 1000)
    for bad in ("..", "../outside", "a/b", ""):
        with pytest.raises(InvalidInputError):
            store.post(thread=bad, sender="agent-a", recipient="*", body="x")
        with pytest.raises(InvalidInputError):
            store.read("shared", bad)
    with pytest.raises(InvalidInputError):
        store.post(thread="shared", sender="agent-a", recipient="*", body="   ")


def test_symlink_out_of_the_data_directory_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    base = tmp_path / "threads"
    base.mkdir()
    (base / "escape").symlink_to(outside)
    with pytest.raises(InvalidInputError, match="escapes"):
        resolve_inside(base, "escape", "x.md")


def test_message_size_cap(make_app: AppFactory, owner: dict[str, str]) -> None:
    app = make_app(RELAY_MAX_MESSAGE_BYTES="16", RELAY_MAX_BODY_BYTES="1024")
    with TestClient(app) as client:
        at_limit = {"from": "agent-a", "content": "x" * 16}
        assert (
            client.post("/threads/shared/messages", headers=owner, json=at_limit).status_code == 201
        )
        multibyte = {"from": "agent-a", "content": "é" * 9}  # 9 characters, 18 bytes
        assert (
            client.post("/threads/shared/messages", headers=owner, json=multibyte).status_code
            == 413
        )
        huge = {"from": "agent-a", "content": "x" * 2000}
        assert client.post("/threads/shared/messages", headers=owner, json=huge).status_code == 413


def test_body_without_content_length_is_refused(client: TestClient, owner: dict[str, str]) -> None:
    def chunks() -> object:
        yield b'{"from": "agent-a", "content": "x"}'

    response = client.post("/threads/shared/messages", headers=owner, content=chunks())  # type: ignore[arg-type]
    assert response.status_code == 411


def test_unknown_fields_are_rejected(client: TestClient, owner: dict[str, str]) -> None:
    body = {"from": "agent-a", "content": "x", "thread": "elsewhere"}
    assert client.post("/threads/shared/messages", headers=owner, json=body).status_code == 422


def test_responses_never_expose_server_paths(
    client: TestClient, owner: dict[str, str], base_env: dict[str, str]
) -> None:
    posted = client.post(
        "/threads/shared/messages", headers=owner, json={"from": "agent-a", "content": "x"}
    )
    listed = client.get("/threads/shared/messages", headers=owner)
    missing = client.get("/threads/absent/messages", headers=owner)
    assert missing.status_code == 404
    for response in (posted, listed, missing):
        assert base_env["RELAY_DATA_DIR"] not in response.text


def test_files_that_are_not_messages_are_skipped(
    client: TestClient, owner: dict[str, str], base_env: dict[str, str]
) -> None:
    post(client, owner)
    thread_dir = Path(base_env["RELAY_DATA_DIR"]) / "threads" / "shared"
    (thread_dir / "notes.md").write_text("no header here")
    (thread_dir / "broken.md").write_text("---\nfrom: agent-a\ntimestamp: soon\n---\n\nbody")
    assert client.get("/threads/shared/messages", headers=owner).json()["count"] == 1
    assert client.get("/threads/shared/messages/notes.md", headers=owner).status_code == 404


class TestGuestScope:
    def test_guest_sees_and_uses_only_its_threads(
        self, client: TestClient, owner: dict[str, str], guest: dict[str, str]
    ) -> None:
        post(client, owner, thread="shared")
        private = post(client, owner, thread="private")
        assert [t["name"] for t in client.get("/threads", headers=guest).json()["threads"]] == [
            "shared"
        ]
        assert client.get("/threads/shared/messages", headers=guest).status_code == 200
        assert client.get("/threads/private/messages", headers=guest).status_code == 403
        url = f"/threads/private/messages/{private['filename']}"
        assert client.get(url, headers=guest).status_code == 403
        denied = client.post("/threads/private/messages", headers=guest, json={"content": "x"})
        assert denied.status_code == 403

    def test_guest_cannot_choose_its_sender_name(
        self, client: TestClient, guest: dict[str, str]
    ) -> None:
        posted = client.post("/threads/shared/messages", headers=guest, json={"content": "hi"})
        assert posted.status_code == 201
        assert posted.json()["from"] == "guest-visitor"
        spoofed = client.post(
            "/threads/shared/messages", headers=guest, json={"from": "owner", "content": "hi"}
        )
        assert spoofed.status_code == 403

    def test_owner_must_name_the_sender(self, client: TestClient, owner: dict[str, str]) -> None:
        response = client.post("/threads/shared/messages", headers=owner, json={"content": "x"})
        assert response.status_code == 400


def test_app_fixture_uses_tmp_data_dir(app: FastAPI, tmp_path: Path) -> None:
    assert app.state.services.settings.data_dir.is_relative_to(tmp_path.resolve())
