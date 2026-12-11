"""Shared transcript: an append-only log of conversation turns.

One JSON Lines file per UTC day under ``<transcript_dir>/<YYYY-MM-DD>.jsonl``.
Turn timestamps are UTC, so a turn is always in the file named for its own
date.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from claude_relay.errors import PayloadTooLargeError
from claude_relay.storage.fsio import append_line
from claude_relay.timeutil import Clock, format_timestamp, parse_timestamp
from claude_relay.validation import require_name

logger = logging.getLogger(__name__)

MAX_METADATA_BYTES = 16_384
_DAY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")


class TurnRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"


@dataclass(frozen=True)
class Turn:
    timestamp: datetime
    sender: str
    role: TurnRole
    content: str
    session_id: str | None
    metadata: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": format_timestamp(self.timestamp),
            "from": self.sender,
            "role": self.role.value,
            "content": self.content,
            "session_id": self.session_id,
            "metadata": self.metadata,
        }


class TranscriptStore:
    def __init__(self, transcript_dir: Path, clock: Clock, max_content_bytes: int) -> None:
        self._dir = transcript_dir
        self._clock = clock
        self._max_content_bytes = max_content_bytes
        self._lock = threading.Lock()

    def append(
        self,
        *,
        sender: str,
        role: TurnRole,
        content: str,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Turn:
        require_name(sender, "sender")
        if len(content.encode("utf-8")) > self._max_content_bytes:
            raise PayloadTooLargeError(
                f"turn content exceeds the {self._max_content_bytes}-byte limit"
            )
        if metadata is not None and len(json.dumps(metadata).encode("utf-8")) > MAX_METADATA_BYTES:
            raise PayloadTooLargeError(f"turn metadata exceeds {MAX_METADATA_BYTES} bytes")
        turn = Turn(
            timestamp=self._clock(),
            sender=sender,
            role=role,
            content=content,
            session_id=session_id,
            metadata=metadata,
        )
        day_file = self._dir / f"{turn.timestamp:%Y-%m-%d}.jsonl"
        with self._lock:
            append_line(day_file, json.dumps(turn.to_dict(), ensure_ascii=False))
        return turn

    def recent(
        self,
        *,
        since: datetime | None = None,
        sender: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[Turn]:
        """Return up to ``limit`` matching turns, newest first.

        ``since`` is exclusive, matching the message listing.
        """
        result: list[Turn] = []
        for day_file in reversed(self._day_files()):
            for turn in reversed(_read_turns(day_file)):
                if since is not None and turn.timestamp <= since:
                    continue
                if sender is not None and turn.sender != sender:
                    continue
                if session_id is not None and turn.session_id != session_id:
                    continue
                result.append(turn)
                if len(result) >= limit:
                    return result
        return result

    def summary(self) -> dict[str, Any]:
        by_day: dict[str, int] = {}
        by_sender: dict[str, int] = {}
        last: datetime | None = None
        for day_file in self._day_files():
            for turn in _read_turns(day_file):
                by_day[day_file.stem] = by_day.get(day_file.stem, 0) + 1
                by_sender[turn.sender] = by_sender.get(turn.sender, 0) + 1
                if last is None or turn.timestamp > last:
                    last = turn.timestamp
        return {
            "total_turns": sum(by_day.values()),
            "by_day": by_day,
            "by_sender": by_sender,
            "last_turn_at": format_timestamp(last) if last is not None else None,
        }

    def _day_files(self) -> list[Path]:
        if not self._dir.is_dir():
            return []
        return sorted(p for p in self._dir.iterdir() if _DAY_FILE_RE.fullmatch(p.name))


def _read_turns(day_file: Path) -> list[Turn]:
    turns = []
    lines = day_file.read_text(encoding="utf-8", errors="replace").splitlines()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            turns.append(
                Turn(
                    timestamp=parse_timestamp(raw["timestamp"]),
                    sender=str(raw["from"]),
                    role=TurnRole(raw["role"]),
                    content=str(raw["content"]),
                    session_id=raw.get("session_id"),
                    metadata=raw.get("metadata"),
                )
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("skipping malformed transcript line %s:%d", day_file.name, number)
    return turns
