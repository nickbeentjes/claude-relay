"""Transcript, pending questions and ideas."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from claude_relay.storage.transcript import MAX_METADATA_BYTES

from .conftest import AppFactory, FakeClock


def turn(client: TestClient, owner: dict[str, str], **fields: object) -> int:
    body = {"from": "agent-a", "role": "assistant", "content": "done", **fields}
    return client.post("/transcript/turns", headers=owner, json=body).status_code


def test_turns_are_filed_by_utc_day_and_returned_newest_first(
    client: TestClient, owner: dict[str, str], clock: FakeClock, base_env: dict[str, str]
) -> None:
    assert turn(client, owner, content="first", session_id="s1") == 201
    clock.advance(days=1)
    assert turn(client, owner, content="second", session_id="s2") == 201
    assert turn(client, owner, content="third", session_id="s1", **{"from": "agent-b"}) == 201
    files = sorted(p.name for p in (Path(base_env["RELAY_DATA_DIR"]) / "transcript").iterdir())
    assert files == ["2026-03-01.jsonl", "2026-03-02.jsonl"]

    def contents(**params: str) -> list[str]:
        response = client.get("/transcript/turns", headers=owner, params=params)
        return [t["content"] for t in response.json()["turns"]]

    assert contents() == ["third", "second", "first"]
    assert contents(limit="1") == ["third"]
    assert contents(**{"from": "agent-b"}) == ["third"]
    assert contents(session_id="s1") == ["third", "first"]
    # 12:00 on 1 March UTC, written with a -08:00 offset.
    assert contents(since="2026-03-01T04:00:00-08:00") == ["third", "second"]
    summary = client.get("/transcript/summary", headers=owner).json()
    assert summary["total_turns"] == 3
    assert summary["by_day"] == {"2026-03-01": 1, "2026-03-02": 2}
    assert summary["by_sender"] == {"agent-a": 2, "agent-b": 1}
    assert summary["last_turn_at"] == "2026-03-02T00:00:00.000000+00:00"


def test_empty_transcript(client: TestClient, owner: dict[str, str]) -> None:
    assert client.get("/transcript/turns", headers=owner).json() == {"count": 0, "turns": []}
    assert client.get("/transcript/summary", headers=owner).json()["last_turn_at"] is None


def test_turn_validation_and_limits(make_app: AppFactory, owner: dict[str, str]) -> None:
    app = make_app(RELAY_MAX_MESSAGE_BYTES="32", RELAY_MAX_BODY_BYTES="65536")
    with TestClient(app) as client:
        assert turn(client, owner, role="narrator") == 422
        assert turn(client, owner, **{"from": "../x"}) == 422
        assert turn(client, owner, content="x" * 33) == 413
        assert turn(client, owner, metadata={"k": "v" * MAX_METADATA_BYTES}) == 413
        assert turn(client, owner, metadata={"handoff": True}) == 201
        assert client.get("/transcript/turns?since=noon", headers=owner).status_code == 400


def test_malformed_transcript_lines_are_skipped(
    client: TestClient, owner: dict[str, str], base_env: dict[str, str]
) -> None:
    assert turn(client, owner) == 201
    day_file = Path(base_env["RELAY_DATA_DIR"]) / "transcript" / "2026-03-01.jsonl"
    with day_file.open("a") as handle:
        handle.write('not json\n\n{"timestamp": "2026-03-01T00:00:00", "from": "a"}\n[1]\n')
    (day_file.parent / "notes.txt").write_text("ignored")
    assert client.get("/transcript/turns", headers=owner).json()["count"] == 1


def test_question_lifecycle(client: TestClient, owner: dict[str, str], clock: FakeClock) -> None:
    body = {"from": "agent-a", "question": "Merge now or wait?", "options": ["merge", "wait"]}
    first = client.post("/questions", headers=owner, json=body)
    second = client.post("/questions", headers=owner, json=body)
    assert first.status_code == second.status_code == 201
    question_id = first.json()["id"]
    assert question_id != second.json()["id"], "same sender, same instant, distinct records"
    assert client.get("/questions", headers=owner).json()["count"] == 2

    clock.advance(minutes=3)
    answer = {"answer": "merge", "answered_by": "lead"}
    answered = client.post(f"/questions/{question_id}/answer", headers=owner, json=answer)
    assert answered.status_code == 200
    assert answered.json()["answered_at"] == "2026-03-01T00:03:00.000000+00:00"
    assert (
        client.post(f"/questions/{question_id}/answer", headers=owner, json=answer).status_code
        == 409
    )
    assert client.get("/questions", headers=owner).json()["count"] == 1
    everything = client.get("/questions?include_answered=true", headers=owner).json()
    assert everything["count"] == 2


def test_question_errors(
    client: TestClient, owner: dict[str, str], base_env: dict[str, str]
) -> None:
    answer = {"answer": "x", "answered_by": "lead"}
    assert client.post("/questions/missing/answer", headers=owner, json=answer).status_code == 404
    assert (
        client.post("/questions/..%2Fguests/answer", headers=owner, json=answer).status_code == 404
    )
    bad = {"from": "agent-a", "question": "q", "options": ["one\ntwo"]}
    assert client.post("/questions", headers=owner, json=bad).status_code == 422
    questions_dir = Path(base_env["RELAY_DATA_DIR"]) / "questions"
    questions_dir.mkdir(parents=True)
    (questions_dir / "broken.json").write_text("[]")
    assert client.get("/questions", headers=owner).json()["count"] == 0
    assert client.post("/questions/broken/answer", headers=owner, json=answer).status_code == 404


def test_ideas(client: TestClient, owner: dict[str, str], clock: FakeClock) -> None:
    assert client.get("/ideas", headers=owner).json() == {"count": 0, "ideas": []}
    for text in ("cache the thread index", "add a digest email"):
        body = {"from": "agent-a", "text": text, "tag": "backlog"}
        assert client.post("/ideas", headers=owner, json=body).status_code == 201
        clock.advance(seconds=1)
    ideas = client.get("/ideas?limit=1", headers=owner).json()["ideas"]
    assert [idea["text"] for idea in ideas] == ["add a digest email"]
    too_long = {"from": "agent-a", "text": "x" * 10_001}
    assert client.post("/ideas", headers=owner, json=too_long).status_code == 422
