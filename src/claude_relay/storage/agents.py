"""Agent registry: who has registered and who has sent a heartbeat recently.

One JSON file per agent under ``<agents_dir>/<identifier>.json``.
"""

from __future__ import annotations

import logging
import threading
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from claude_relay.errors import NotFoundError
from claude_relay.storage.fsio import write_atomic
from claude_relay.timeutil import Clock, to_utc
from claude_relay.validation import Name, SingleLine, require_name, resolve_inside

logger = logging.getLogger(__name__)

ShortText = Annotated[str, Field(max_length=100, pattern=r"^[^\r\n]*$")]


class AgentState(StrEnum):
    IDLE = "idle"
    WORKING = "working"
    BLOCKED = "blocked"
    WAITING_ON_USER = "waiting-on-user"
    WAITING_ON_AGENT = "waiting-on-agent"
    DONE = "done"
    ERROR = "error"


class AgentRecord(BaseModel):
    """The stored state of one agent. Timestamps always carry a UTC offset."""

    model_config = ConfigDict(extra="ignore")

    identifier: Name
    role: ShortText
    location: ShortText
    model: ShortText
    capabilities: list[ShortText] = Field(default_factory=list, max_length=32)
    first_seen: AwareDatetime
    last_seen: AwareDatetime
    last_heartbeat: AwareDatetime | None = None
    state: AgentState = AgentState.IDLE
    current_task: SingleLine | None = None
    percent_complete: Annotated[float, Field(ge=0, le=100)] | None = None
    blocked_on: SingleLine | None = None
    eta: SingleLine | None = None
    session_id: SingleLine | None = None
    token_id: Name | None = None
    """Id of the token that last registered this agent, recorded by the relay."""

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class AgentRegistry:
    def __init__(self, agents_dir: Path, clock: Clock, active_window: timedelta) -> None:
        self._agents_dir = agents_dir
        self._clock = clock
        self._active_window = active_window
        # Register and heartbeat are read-modify-write; serialise them so two
        # requests for the same agent cannot interleave inside this process.
        self._lock = threading.Lock()

    def register(
        self,
        *,
        identifier: str,
        role: str,
        location: str,
        model: str,
        capabilities: list[str],
        token_id: str | None = None,
    ) -> AgentRecord:
        """Create or update an agent, keeping ``first_seen`` and live state."""
        require_name(identifier, "agent identifier")
        now = self._clock()
        with self._lock:
            existing = self._load(identifier)
            if existing is None:
                record = AgentRecord(
                    identifier=identifier,
                    role=role,
                    location=location,
                    model=model,
                    capabilities=capabilities,
                    first_seen=now,
                    last_seen=now,
                    token_id=token_id,
                )
            else:
                record = existing.model_copy(
                    update={
                        "role": role,
                        "location": location,
                        "model": model,
                        "capabilities": capabilities,
                        "last_seen": now,
                        "token_id": token_id,
                    }
                )
            self._save(record)
        return record

    def heartbeat(
        self,
        *,
        identifier: str,
        state: AgentState,
        current_task: str | None = None,
        percent_complete: float | None = None,
        blocked_on: str | None = None,
        eta: str | None = None,
        session_id: str | None = None,
    ) -> AgentRecord:
        require_name(identifier, "agent identifier")
        now = self._clock()
        with self._lock:
            existing = self._load(identifier)
            if existing is None:
                raise NotFoundError(f"agent not registered: {identifier}")
            record = existing.model_copy(
                update={
                    "last_seen": now,
                    "last_heartbeat": now,
                    "state": state,
                    "current_task": current_task,
                    "percent_complete": percent_complete,
                    "blocked_on": blocked_on,
                    "eta": eta,
                    "session_id": session_id,
                }
            )
            self._save(record)
        return record

    def get(self, identifier: str) -> AgentRecord:
        require_name(identifier, "agent identifier")
        record = self._load(identifier)
        if record is None:
            raise NotFoundError(f"agent not registered: {identifier}")
        return record

    def holders_of(self, name: str) -> list[str | None]:
        """Who registered each record whose identifier equals ``name`` ignoring case.

        One entry per matching record: the ``token_id`` the relay stamped on
        it, or ``None`` for a record with no token id or one that cannot be
        parsed. An empty list means the name is not an agent identifier.

        Case is ignored because two identifiers that differ only in case are
        the same file on a case-insensitive filesystem. An unreadable record
        still counts, as one that nobody is known to own: callers use this
        to decide whether a name is taken, and an unreadable file is not
        proof that it is free.
        """
        if not self._agents_dir.is_dir():
            return []
        folded = name.casefold()
        holders: list[str | None] = []
        for path in sorted(self._agents_dir.glob("*.json")):
            if path.stem.casefold() != folded:
                continue
            record = _parse(path)
            holders.append(record.token_id if record is not None else None)
        return holders

    def list_all(self) -> list[AgentRecord]:
        if not self._agents_dir.is_dir():
            return []
        records = []
        for path in sorted(self._agents_dir.glob("*.json")):
            record = _parse(path)
            if record is not None:
                records.append(record)
        return records

    def list_active(self) -> list[AgentRecord]:
        """Agents whose last heartbeat falls inside the active window.

        Both sides of the comparison are aware datetimes, so a record written
        with any UTC offset is placed correctly on the timeline.
        """
        cutoff = self._clock() - self._active_window
        return [
            record
            for record in self.list_all()
            if record.last_heartbeat is not None and to_utc(record.last_heartbeat) >= cutoff
        ]

    def _path(self, identifier: str) -> Path:
        return resolve_inside(self._agents_dir, f"{identifier}.json")

    def _load(self, identifier: str) -> AgentRecord | None:
        path = self._path(identifier)
        return _parse(path) if path.is_file() else None

    def _save(self, record: AgentRecord) -> None:
        write_atomic(self._path(record.identifier), record.model_dump_json(indent=2))


def _parse(path: Path) -> AgentRecord | None:
    try:
        return AgentRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except (ValidationError, UnicodeDecodeError) as exc:
        logger.warning("skipping unreadable agent record %s: %s", path.name, type(exc).__name__)
        return None
