"""Append-only audit log.

One JSON object per line: when, which token id, what it tried, on which
compartment and thread, and how it ended. There are no message bodies and no
token values in it, and nothing in the relay rewrites or truncates the file.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from claude_relay.storage.fsio import append_line
from claude_relay.timeutil import Clock, format_timestamp

logger = logging.getLogger(__name__)

FIELDS = ("ts", "token_id", "action", "compartment", "thread", "result")


class AuditLog:
    def __init__(self, path: Path, clock: Clock) -> None:
        self._path = path
        self._clock = clock

    def record(
        self,
        token_id: str | None,
        action: str,
        result: str,
        *,
        compartment: str | None = None,
        thread: str | None = None,
    ) -> None:
        entry = {
            "ts": format_timestamp(self._clock()),
            "token_id": token_id,
            "action": action,
            "compartment": compartment,
            "thread": thread,
            "result": result,
        }
        append_line(self._path, json.dumps(entry, separators=(",", ":")))

    def entries(self) -> list[dict[str, Any]]:
        """Every well-formed entry, oldest first. Used by the admin CLI."""
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        entries = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                logger.warning("skipping a malformed audit line")
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    def last_used(self) -> dict[str, str]:
        """Timestamp of the newest entry per token id.

        Entries are written by :meth:`record` in one fixed-width UTC format,
        so here, and only here, comparing the strings orders them in time.
        """
        latest: dict[str, str] = {}
        for entry in self.entries():
            token_id, stamp = entry.get("token_id"), entry.get("ts")
            if isinstance(token_id, str) and isinstance(stamp, str):
                latest[token_id] = max(stamp, latest.get(token_id, ""))
        return latest
