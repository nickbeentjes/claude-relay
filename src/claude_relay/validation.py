"""Input validation for anything that ends up in a filesystem path.

Names are validated against an allowlist pattern and rejected when they do not
match; they are never silently rewritten. Paths built from validated names are
additionally checked to resolve inside their base directory.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

from pydantic import StringConstraints

from claude_relay.errors import InvalidInputError

# Starts with a letter or digit, so ".", ".." and hidden names cannot match;
# no path separators, whitespace or shell metacharacters.
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
MESSAGE_FILENAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.md$"
RECORD_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,150}$"

_NAME_RE = re.compile(NAME_PATTERN)
_MESSAGE_FILENAME_RE = re.compile(MESSAGE_FILENAME_PATTERN)
_RECORD_ID_RE = re.compile(RECORD_ID_PATTERN)

Name = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]
MessageFilename = Annotated[str, StringConstraints(pattern=MESSAGE_FILENAME_PATTERN)]
SingleLine = Annotated[str, StringConstraints(pattern=r"^[^\r\n]*$", max_length=500)]


def require_name(value: str, what: str) -> str:
    """Return ``value`` if it is a valid thread, agent or sender name."""
    if not _NAME_RE.fullmatch(value):
        raise InvalidInputError(
            f"invalid {what}: use 1-64 characters from A-Z a-z 0-9 . _ - "
            "starting with a letter or digit"
        )
    return value


def require_message_filename(value: str) -> str:
    if not _MESSAGE_FILENAME_RE.fullmatch(value):
        raise InvalidInputError("invalid message filename")
    return value


def require_record_id(value: str, what: str) -> str:
    if not _RECORD_ID_RE.fullmatch(value):
        raise InvalidInputError(f"invalid {what}")
    return value


def resolve_inside(base: Path, *parts: str) -> Path:
    """Join ``parts`` onto ``base`` and prove the result stays inside ``base``.

    The patterns above already exclude separators and dot-names. This second
    check also covers symlinks placed in the data directory.
    """
    root = base.resolve()
    candidate = root.joinpath(*parts).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise InvalidInputError("path escapes the data directory")
    return candidate
