"""Failure paths of the storage primitives and wiring checks."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from fastapi import APIRouter

from claude_relay import app as app_module
from claude_relay.auth import OWNER, require_owner
from claude_relay.config import Settings
from claude_relay.errors import InvalidInputError, NotFoundError, RelayError
from claude_relay.mcp.tools import MEMORY_TOOLS
from claude_relay.services import build_services
from claude_relay.storage import fsio
from claude_relay.storage.records import IdeaStore
from claude_relay.validation import require_record_id

from .conftest import FakeClock


def _fail(*_: object) -> None:
    raise OSError("disk full")


def test_failed_write_leaves_no_partial_or_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "record.json"
    fsio.write_atomic(target, "old")
    monkeypatch.setattr(os, "fsync", _fail)
    with pytest.raises(OSError, match="disk full"):
        fsio.write_atomic(target, "new")
    assert target.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["record.json"]


def test_failed_rename_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "replace", _fail)
    with pytest.raises(OSError, match="disk full"):
        fsio.write_atomic(tmp_path / "record.json", "new")
    assert list(tmp_path.iterdir()) == []


def test_create_exclusive_refuses_to_replace(tmp_path: Path) -> None:
    target = tmp_path / "a.md"
    fsio.create_exclusive(target, "first")
    with pytest.raises(FileExistsError):
        fsio.create_exclusive(target, "second")
    assert target.read_text() == "first"
    assert target.stat().st_mode & 0o077 == 0
    assert [p.name for p in tmp_path.iterdir()] == ["a.md"]


def test_append_line_rejects_embedded_newline(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="single line"):
        fsio.append_line(tmp_path / "log.jsonl", "one\ntwo")


def test_record_id_collision_retries_then_gives_up(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = IdeaStore(tmp_path, clock)
    suffixes = iter(["aaaaaa", "aaaaaa", "bbbbbb"])
    monkeypatch.setattr("claude_relay.storage.records._random_suffix", lambda: next(suffixes))
    first = store.add(sender="agent-a", text="one", tag=None)
    second = store.add(sender="agent-a", text="two", tag=None)
    assert first["id"].endswith("aaaaaa")
    assert second["id"].endswith("bbbbbb")
    monkeypatch.setattr("claude_relay.storage.records._random_suffix", lambda: "aaaaaa")
    with pytest.raises(RelayError, match="unique"):
        store.add(sender="agent-a", text="three", tag=None)
    assert [idea["text"] for idea in store.list_ideas()] == ["two", "one"]


def test_record_id_validation() -> None:
    with pytest.raises(InvalidInputError):
        require_record_id("../x", "question id")


def test_unguarded_router_stops_the_application_from_starting(
    base_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    unguarded = APIRouter(tags=["oops"])
    monkeypatch.setattr(
        app_module,
        "PROTECTED_ROUTERS",
        (*app_module.PROTECTED_ROUTERS, (unguarded, require_owner)),
    )
    with pytest.raises(RuntimeError, match="not guarded"):
        app_module.create_app(Settings.from_env(base_env))


def test_memory_tool_without_backend_is_an_error(base_env: dict[str, str]) -> None:
    services = build_services(Settings.from_env(base_env))
    with pytest.raises(NotFoundError):
        asyncio.run(MEMORY_TOOLS[0].call(services, OWNER, {"q": "x"}))
