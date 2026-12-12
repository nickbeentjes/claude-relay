"""Threads and messages, stored as one Markdown file per message.

Layout: ``<threads_dir>/<thread>/<sender>-<utc timestamp>-<suffix>.md``.
Each file starts with a small ``key: value`` header block followed by the
message body. The header is written by the relay: ``token_id`` is the id of
the token that made the request, so a reader can tell who really wrote a
message whatever its ``from`` field says.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_relay.errors import (
    InvalidInputError,
    NotFoundError,
    PayloadTooLargeError,
    RelayError,
)
from claude_relay.storage.fsio import create_exclusive
from claude_relay.timeutil import Clock, format_timestamp, parse_timestamp
from claude_relay.validation import (
    NAME_PATTERN,
    require_message_filename,
    require_name,
    resolve_inside,
)

logger = logging.getLogger(__name__)

BROADCAST = "*"
_HEADER_RE = re.compile(r"\A---\n(.*?)\n---\n\n?", re.DOTALL)
_THREAD_RE = re.compile(NAME_PATTERN)
_MAX_NAME_ATTEMPTS = 8


def _random_suffix() -> str:
    return secrets.token_hex(3)


@dataclass(frozen=True)
class Message:
    thread: str
    filename: str
    sender: str
    recipient: str
    timestamp: datetime
    in_reply_to: str | None
    body: str
    token_id: str | None = None
    """Id of the token that wrote the message; ``None`` for files written before 0.2."""

    @property
    def is_direct(self) -> bool:
        return self.recipient != BROADCAST

    def to_dict(self, *, include_body: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "thread": self.thread,
            "filename": self.filename,
            "from": self.sender,
            "to": self.recipient,
            "timestamp": format_timestamp(self.timestamp),
            "in_reply_to": self.in_reply_to,
            "token_id": self.token_id,
            "size": len(self.body.encode("utf-8")),
        }
        if include_body:
            data["content"] = self.body
        return data


Visible = Callable[[Message], bool]


@dataclass(frozen=True)
class ThreadInfo:
    name: str
    message_count: int
    last_activity: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "message_count": self.message_count,
            "last_activity": (
                format_timestamp(self.last_activity) if self.last_activity is not None else None
            ),
        }


@dataclass(frozen=True)
class MessagePage:
    """The newest matching messages, oldest first, and how many were cut off."""

    messages: list[Message]
    omitted_older: int


class MessageStore:
    def __init__(
        self,
        threads_dir: Path,
        clock: Clock,
        max_message_bytes: int,
        suffix_factory: Callable[[], str] = _random_suffix,
        after_write: Callable[[str, str], object] | None = None,
    ) -> None:
        self._threads_dir = threads_dir
        self._clock = clock
        self._max_message_bytes = max_message_bytes
        self._suffix_factory = suffix_factory
        self._after_write = after_write

    def post(
        self,
        *,
        thread: str,
        sender: str,
        recipient: str,
        body: str,
        in_reply_to: str | None = None,
        token_id: str | None = None,
    ) -> Message:
        """Write a new message and return it. Never overwrites an existing file."""
        require_name(thread, "thread name")
        if token_id is not None:
            require_name(token_id, "token id")
        require_name(sender, "sender")
        if recipient != BROADCAST:
            require_name(recipient, "recipient")
        if in_reply_to is not None:
            require_message_filename(in_reply_to)
        if not body.strip():
            raise InvalidInputError("message content is empty")
        if len(body.encode("utf-8")) > self._max_message_bytes:
            raise PayloadTooLargeError(
                f"message content exceeds the {self._max_message_bytes}-byte limit"
            )

        timestamp = self._clock()
        headers = [
            f"from: {sender}",
            f"to: {recipient}",
            f"timestamp: {format_timestamp(timestamp)}",
            f"thread: {thread}",
        ]
        if in_reply_to is not None:
            headers.append(f"in_reply_to: {in_reply_to}")
        if token_id is not None:
            headers.append(f"token_id: {token_id}")
        text = "---\n" + "\n".join(headers) + "\n---\n\n" + body

        stamp = timestamp.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        for _ in range(_MAX_NAME_ATTEMPTS):
            filename = f"{sender}-{stamp}-{self._suffix_factory()}.md"
            target = resolve_inside(self._threads_dir, thread, filename)
            try:
                create_exclusive(target, text)
            except FileExistsError:
                continue
            if self._after_write is not None:
                # The message is stored; what follows (publishing it to other
                # nodes) reports its own outcome and never undoes the write.
                self._after_write(thread, filename)
            return Message(
                thread=thread,
                filename=filename,
                sender=sender,
                recipient=recipient,
                timestamp=timestamp,
                in_reply_to=in_reply_to,
                body=body,
                token_id=token_id,
            )
        raise RelayError("could not allocate a unique message filename")

    def list_threads(
        self,
        *,
        include: Callable[[str], bool] | None = None,
        visible: Visible | None = None,
    ) -> list[ThreadInfo]:
        """Summarise threads.

        ``include`` selects threads by name; a thread it rejects is not
        opened at all. ``visible`` selects messages inside the included
        threads, so counts and activity times cover only what the caller may
        read.
        """
        if not self._threads_dir.is_dir():
            return []
        result = []
        for entry in sorted(self._threads_dir.iterdir()):
            if not entry.is_dir() or not _THREAD_RE.fullmatch(entry.name):
                continue
            if include is not None and not include(entry.name):
                continue
            paths = _message_paths(entry)
            if visible is not None:
                paths = [
                    path
                    for path in paths
                    if (message := _load(entry.name, path)) is not None and visible(message)
                ]
            mtimes = [path.stat().st_mtime for path in paths]
            result.append(
                ThreadInfo(
                    name=entry.name,
                    message_count=len(mtimes),
                    last_activity=datetime.fromtimestamp(max(mtimes), tz=UTC) if mtimes else None,
                )
            )
        return result

    def list_messages(
        self,
        thread: str,
        *,
        since: datetime | None = None,
        sender: str | None = None,
        limit: int = 50,
        visible: Visible | None = None,
    ) -> MessagePage:
        """Return messages strictly newer than ``since``, optionally by sender.

        ``since`` is exclusive so a client can pass the timestamp of the last
        message it has seen and receive only what follows.
        """
        require_name(thread, "thread name")
        thread_dir = resolve_inside(self._threads_dir, thread)
        if not thread_dir.is_dir():
            raise NotFoundError(f"thread not found: {thread}")
        matching = []
        for path in _message_paths(thread_dir):
            message = _load(thread, path)
            if message is None:
                continue
            if since is not None and message.timestamp <= since:
                continue
            if sender is not None and message.sender != sender:
                continue
            if visible is not None and not visible(message):
                continue
            matching.append(message)
        matching.sort(key=lambda m: (m.timestamp, m.filename))
        kept = matching[-limit:]
        return MessagePage(messages=kept, omitted_older=len(matching) - len(kept))

    def read(self, thread: str, filename: str) -> Message:
        require_name(thread, "thread name")
        require_message_filename(filename)
        path = resolve_inside(self._threads_dir, thread, filename)
        message = _load(thread, path) if path.is_file() else None
        if message is None:
            raise NotFoundError("message not found")
        return message


def _message_paths(thread_dir: Path) -> list[Path]:
    return [p for p in thread_dir.glob("*.md") if p.is_file() and not p.name.startswith(".")]


def _load(thread: str, path: Path) -> Message | None:
    """Parse one message file; a file that is not a valid message is skipped."""
    text = path.read_text(encoding="utf-8", errors="replace")
    match = _HEADER_RE.match(text)
    if match is None:
        logger.warning("skipping %s/%s: no header block", thread, path.name)
        return None
    headers: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, separator, value = line.partition(":")
        if separator:
            headers[key.strip()] = value.strip()
    try:
        timestamp = parse_timestamp(headers["timestamp"])
        sender = headers["from"]
    except (KeyError, ValueError):
        logger.warning("skipping %s/%s: missing or invalid header fields", thread, path.name)
        return None
    return Message(
        thread=thread,
        filename=path.name,
        sender=sender,
        recipient=headers.get("to", BROADCAST),
        timestamp=timestamp,
        in_reply_to=headers.get("in_reply_to"),
        body=text[match.end() :],
        token_id=headers.get("token_id"),
    )
