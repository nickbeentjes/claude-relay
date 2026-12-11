"""Small JSON record stores: pending questions and ideas.

A question is something an agent needs a person (or the orchestrating agent)
to decide; it stays open until answered. An idea is a note dropped for later.
Both are one JSON file per record, named so that a directory listing sorts
chronologically.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from datetime import UTC
from pathlib import Path
from typing import Any

from claude_relay.errors import ConflictError, NotFoundError, RelayError
from claude_relay.storage.fsio import create_exclusive, write_atomic
from claude_relay.timeutil import Clock, format_timestamp
from claude_relay.validation import require_name, require_record_id, resolve_inside

logger = logging.getLogger(__name__)

_MAX_NAME_ATTEMPTS = 8


def _random_suffix() -> str:
    return secrets.token_hex(3)


class _RecordDir:
    """Create, read and list JSON records in one directory."""

    def __init__(self, directory: Path, clock: Clock) -> None:
        self._dir = directory
        self._clock = clock

    def create(self, sender: str, fields: dict[str, Any]) -> dict[str, Any]:
        require_name(sender, "sender")
        now = self._clock()
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        for _ in range(_MAX_NAME_ATTEMPTS):
            record_id = f"{stamp}-{sender}-{_random_suffix()}"
            record = {"id": record_id, "from": sender, "timestamp": format_timestamp(now), **fields}
            try:
                create_exclusive(self.path(record_id), json.dumps(record, indent=2))
            except FileExistsError:
                continue
            return record
        raise RelayError("could not allocate a unique record id")

    def path(self, record_id: str) -> Path:
        return resolve_inside(self._dir, f"{record_id}.json")

    def load(self, record_id: str, what: str) -> dict[str, Any]:
        require_record_id(record_id, f"{what} id")
        path = self.path(record_id)
        record = _parse(path) if path.is_file() else None
        if record is None:
            raise NotFoundError(f"{what} not found")
        return record

    def list_all(self) -> list[dict[str, Any]]:
        if not self._dir.is_dir():
            return []
        records = []
        for path in sorted(self._dir.glob("*.json")):
            record = _parse(path)
            if record is not None:
                records.append(record)
        return records

    def now(self) -> str:
        return format_timestamp(self._clock())


class QuestionStore:
    def __init__(self, directory: Path, clock: Clock) -> None:
        self._records = _RecordDir(directory, clock)
        self._lock = threading.Lock()

    def ask(
        self, *, sender: str, question: str, context: str | None, options: list[str]
    ) -> dict[str, Any]:
        return self._records.create(
            sender,
            {
                "question": question,
                "context": context,
                "options": options,
                "answer": None,
                "answered_by": None,
                "answered_at": None,
            },
        )

    def list_questions(self, *, include_answered: bool = False) -> list[dict[str, Any]]:
        return [
            record
            for record in self._records.list_all()
            if include_answered or record.get("answer") is None
        ]

    def answer(self, *, question_id: str, answer: str, answered_by: str) -> dict[str, Any]:
        require_name(answered_by, "answered_by")
        with self._lock:
            record = self._records.load(question_id, "question")
            if record.get("answer") is not None:
                raise ConflictError("question has already been answered")
            record.update(
                {"answer": answer, "answered_by": answered_by, "answered_at": self._records.now()}
            )
            write_atomic(self._records.path(question_id), json.dumps(record, indent=2))
        return record


class IdeaStore:
    def __init__(self, directory: Path, clock: Clock) -> None:
        self._records = _RecordDir(directory, clock)

    def add(self, *, sender: str, text: str, tag: str | None) -> dict[str, Any]:
        return self._records.create(sender, {"text": text, "tag": tag})

    def list_ideas(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Newest first."""
        return list(reversed(self._records.list_all()))[:limit]


def _parse(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        record = None
    if not isinstance(record, dict) or "id" not in record:
        logger.warning("skipping unreadable record %s", path.name)
        return None
    return record
