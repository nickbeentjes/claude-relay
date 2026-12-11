"""Launching Claude Code processes on the relay host.

This is the most powerful thing the relay does, so every control is explicit:

* disabled unless ``RELAY_SPAWN_ENABLED`` is set;
* owner token only (enforced by the route and by the MCP tool registry);
* the working directory must lie inside ``RELAY_SPAWN_ROOTS``;
* the process is started without a shell, with a fixed argument list;
* by default it runs with ``--permission-mode dontAsk`` and a settings file
  that allows read-only tools and denies the rest, so anything that would
  need approval is refused, and with no MCP servers;
* ``--dangerously-skip-permissions`` is used only when
  ``RELAY_SPAWN_SKIP_PERMISSIONS`` is set;
* the child does not inherit the relay's own ``RELAY_*`` variables, so it
  never sees the owner token.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
from collections.abc import Mapping
from datetime import UTC
from enum import StrEnum
from pathlib import Path
from typing import Any

from claude_relay.config import SpawnSettings
from claude_relay.errors import (
    ForbiddenError,
    InvalidInputError,
    NotFoundError,
    PayloadTooLargeError,
    RelayError,
    TooManyRequestsError,
)
from claude_relay.storage.fsio import ensure_dir, write_atomic
from claude_relay.timeutil import Clock, format_timestamp
from claude_relay.validation import require_name, require_record_id, resolve_inside

logger = logging.getLogger(__name__)

RESTRICTED = "restricted"
SKIP_PERMISSIONS = "skip-permissions"
_ENV_PREFIX_WITHHELD = "RELAY_"


class SpawnModel(StrEnum):
    OPUS = "opus"
    SONNET = "sonnet"
    HAIKU = "haiku"


class SpawnManager:
    def __init__(
        self,
        settings: SpawnSettings,
        spawns_dir: Path,
        clock: Clock,
        max_task_bytes: int,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self._settings = settings
        self._dir = spawns_dir
        self._clock = clock
        self._max_task_bytes = max_task_bytes
        self._base_env = dict(os.environ if base_env is None else base_env)
        self._in_flight: set[str] = set()
        # The event loop keeps only weak references to tasks; hold strong ones
        # so a watcher cannot be garbage-collected before the child exits.
        self._watchers: set[asyncio.Task[None]] = set()

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    @property
    def permission_mode(self) -> str:
        return SKIP_PERMISSIONS if self._settings.skip_permissions else RESTRICTED

    def build_command(self, model: SpawnModel) -> list[str]:
        """The exact argument vector used to start the child. No shell is involved."""
        command = [self._settings.claude_bin, "--print", "--model", model.value]
        if self._settings.skip_permissions:
            return [*command, "--dangerously-skip-permissions"]
        return [
            *command,
            "--permission-mode",
            "dontAsk",
            "--strict-mcp-config",
            "--settings",
            str(self._settings.settings_file),
        ]

    def child_env(self) -> dict[str, str]:
        """The relay's environment minus its own configuration and secrets."""
        return {
            key: value
            for key, value in self._base_env.items()
            if not key.startswith(_ENV_PREFIX_WITHHELD)
        }

    async def start(
        self,
        *,
        directory: str,
        task: str,
        model: SpawnModel,
        requested_by: str,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Validate the request, start the child and return its record."""
        if not self._settings.enabled:
            raise ForbiddenError("spawning is disabled on this relay")
        require_name(requested_by, "requested_by")
        label = require_name(name, "name") if name is not None else "agent"
        if not task.strip():
            raise InvalidInputError("task is empty")
        encoded_task = task.encode("utf-8")
        if len(encoded_task) > self._max_task_bytes:
            raise PayloadTooLargeError(f"task exceeds the {self._max_task_bytes}-byte limit")
        work_dir = self._resolve_directory(directory)
        if len(self._in_flight) >= self._settings.max_concurrent:
            raise TooManyRequestsError(
                f"{self._settings.max_concurrent} spawned agents are already running"
            )

        started = self._clock()
        stamp = started.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        handle = f"spawn-{stamp}-{label}-{secrets.token_hex(3)}"
        ensure_dir(self._dir)
        log_path = self._dir / f"{handle}.log"
        self._in_flight.add(handle)
        try:
            log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.build_command(model),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=log_fd,
                    stderr=asyncio.subprocess.STDOUT,
                    cwd=work_dir,
                    env=self.child_env(),
                    start_new_session=True,
                )
            finally:
                os.close(log_fd)
        except OSError as exc:
            self._in_flight.discard(handle)
            logger.error("spawn %s failed to start: %s", handle, type(exc).__name__)
            raise RelayError("could not start the Claude Code executable") from exc

        record: dict[str, Any] = {
            "handle": handle,
            "directory": str(work_dir),
            "model": model.value,
            "requested_by": requested_by,
            "permission_mode": self.permission_mode,
            "started_at": format_timestamp(started),
            "finished_at": None,
            "exit_code": None,
        }
        self._save(record)
        logger.info(
            "spawn %s started by %s (model=%s, mode=%s)",
            handle,
            requested_by,
            model.value,
            self.permission_mode,
        )
        watcher = asyncio.create_task(self._watch(process, encoded_task, record))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)
        return self._describe(record)

    def list_spawns(self) -> list[dict[str, Any]]:
        if not self._dir.is_dir():
            return []
        records = []
        for path in sorted(self._dir.glob("spawn-*.json")):
            record = _parse(path)
            if record is not None:
                records.append(self._describe(record))
        return records

    def get(self, handle: str) -> dict[str, Any]:
        return self._describe(self._load(handle))

    def read_log(self, handle: str, max_bytes: int) -> str:
        """Return up to the last ``max_bytes`` of the child's combined output."""
        self._load(handle)
        log_path = resolve_inside(self._dir, f"{handle}.log")
        if not log_path.is_file():
            return ""
        with log_path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - max_bytes))
            return stream.read().decode("utf-8", errors="replace")

    async def shutdown(self) -> None:
        """Stop watching children. They are not killed; see README, Status."""
        watchers = list(self._watchers)
        for watcher in watchers:
            watcher.cancel()
        for watcher in watchers:
            with contextlib.suppress(asyncio.CancelledError):
                await watcher

    def _resolve_directory(self, directory: str) -> Path:
        requested = Path(directory)
        if not requested.is_absolute():
            raise InvalidInputError("directory must be an absolute path")
        resolved = requested.resolve()
        if not any(resolved.is_relative_to(root) for root in self._settings.roots):
            raise ForbiddenError("directory is outside the configured spawn roots")
        if not resolved.is_dir():
            raise InvalidInputError("directory does not exist")
        return resolved

    async def _watch(
        self, process: asyncio.subprocess.Process, task: bytes, record: dict[str, Any]
    ) -> None:
        try:
            await process.communicate(input=task)
            record["exit_code"] = process.returncode
            record["finished_at"] = format_timestamp(self._clock())
            self._save(record)
            logger.info("spawn %s exited with code %s", record["handle"], process.returncode)
        finally:
            self._in_flight.discard(record["handle"])

    def _describe(self, record: dict[str, Any]) -> dict[str, Any]:
        if record["handle"] in self._in_flight:
            state = "running"
        elif record.get("finished_at") is not None:
            state = "finished"
        else:
            state = "lost"  # the relay restarted while the child was running
        return {**record, "state": state}

    def _load(self, handle: str) -> dict[str, Any]:
        require_record_id(handle, "spawn handle")
        path = resolve_inside(self._dir, f"{handle}.json")
        record = _parse(path) if path.is_file() else None
        if record is None:
            raise NotFoundError("spawn not found")
        return record

    def _save(self, record: dict[str, Any]) -> None:
        write_atomic(self._dir / f"{record['handle']}.json", json.dumps(record, indent=2))


def _parse(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        record = None
    if not isinstance(record, dict) or "handle" not in record:
        logger.warning("skipping unreadable spawn record %s", path.name)
        return None
    return record
