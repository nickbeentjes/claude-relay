"""Configuration, read entirely from environment variables.

There are no host-specific defaults: nothing here names a home directory, a
hostname or another service. The only required variable is the owner token,
and the service refuses to start without one. There is no built-in or
fallback secret anywhere: a missing, short, placeholder or low-variety token
is a start-up error.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from importlib import resources
from pathlib import Path

from claude_relay.errors import InvalidInputError
from claude_relay.scopes import CompartmentPolicy, require_compartment

MIN_TOKEN_LENGTH = 32
MIN_DISTINCT_CHARACTERS = 10
# Substrings of values people paste from examples and tutorials. A token that
# contains one was not generated, whatever its length.
PLACEHOLDER_FRAGMENTS = (
    "letmein",
    "changeme",
    "change-me",
    "change_me",
    "placeholder",
    "password",
    "example",
    "replace",
    "your-token",
    "your_token",
    "secret",
    "dev-token",
    "test-token",
    "xxxxxxxx",
    "00000000",
    "12345678",
)
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off", ""})


class ConfigError(Exception):
    """Raised when the environment does not describe a safe, runnable service."""


@dataclass(frozen=True)
class SpawnSettings:
    """Controls for launching Claude Code processes. Disabled unless opted in."""

    enabled: bool
    roots: tuple[Path, ...]
    max_concurrent: int
    claude_bin: str
    settings_file: Path
    skip_permissions: bool


@dataclass(frozen=True)
class Settings:
    owner_token: str
    data_dir: Path
    host: str
    port: int
    tokens_file: Path
    audit_file: Path
    compartments: CompartmentPolicy
    max_message_bytes: int
    max_body_bytes: int
    active_window: timedelta
    spawn: SpawnSettings
    memory_url: str | None
    memory_token: str | None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Build settings from ``env`` (default: the process environment)."""
        source = os.environ if env is None else env

        owner_token = require_real_secret(source.get("RELAY_OWNER_TOKEN", ""), "RELAY_OWNER_TOKEN")

        data_dir = Path(source.get("RELAY_DATA_DIR", "data")).expanduser().resolve()
        if source.get("RELAY_GUESTS_FILE", ""):
            raise ConfigError(
                "RELAY_GUESTS_FILE is no longer read: guest tokens were replaced by scoped "
                "tokens (`claude-relay tokens issue`); reissue them and remove the variable"
            )
        tokens_file = _path(source, "RELAY_TOKENS_FILE", data_dir / "tokens.json")
        audit_file = _path(source, "RELAY_AUDIT_FILE", data_dir / "audit.jsonl")

        max_message_bytes = _int(source, "RELAY_MAX_MESSAGE_BYTES", 262_144, minimum=1)
        max_body_bytes = _int(source, "RELAY_MAX_BODY_BYTES", 1_048_576, minimum=1024)
        if max_message_bytes > max_body_bytes:
            raise ConfigError("RELAY_MAX_MESSAGE_BYTES cannot exceed RELAY_MAX_BODY_BYTES")

        memory_url = source.get("RELAY_MEMORY_URL", "").rstrip("/") or None
        if memory_url is not None and not memory_url.startswith(("http://", "https://")):
            raise ConfigError("RELAY_MEMORY_URL must start with http:// or https://")

        return cls(
            owner_token=owner_token,
            data_dir=data_dir,
            host=source.get("RELAY_HOST", "127.0.0.1"),
            port=_int(source, "RELAY_PORT", 8080, minimum=1, maximum=65535),
            tokens_file=tokens_file,
            audit_file=audit_file,
            compartments=_compartments(source),
            max_message_bytes=max_message_bytes,
            max_body_bytes=max_body_bytes,
            active_window=timedelta(
                seconds=_int(source, "RELAY_ACTIVE_WINDOW_SECONDS", 300, minimum=1)
            ),
            spawn=_spawn_settings(source),
            memory_url=memory_url,
            memory_token=source.get("RELAY_MEMORY_TOKEN") or None,
        )


def require_real_secret(value: str, key: str) -> str:
    """Return ``value`` if it could be a generated secret; raise ``ConfigError`` if not."""
    if len(value) < MIN_TOKEN_LENGTH or any(c.isspace() for c in value):
        raise ConfigError(
            f"{key} must be set to at least {MIN_TOKEN_LENGTH} "
            "non-whitespace characters (generate one with `claude-relay token`)"
        )
    lowered = value.lower()
    if any(fragment in lowered for fragment in PLACEHOLDER_FRAGMENTS):
        raise ConfigError(
            f"{key} looks like a placeholder, not a generated secret "
            "(generate one with `claude-relay token`)"
        )
    if len(set(value)) < MIN_DISTINCT_CHARACTERS:
        raise ConfigError(
            f"{key} has too little variety to be a generated secret "
            "(generate one with `claude-relay token`)"
        )
    return value


def _path(source: Mapping[str, str], key: str, default: Path) -> Path:
    raw = source.get(key, "")
    return Path(raw).expanduser().resolve() if raw else default


def _compartments(source: Mapping[str, str]) -> CompartmentPolicy:
    try:
        default = require_compartment(source.get("RELAY_DEFAULT_COMPARTMENT", "") or "main")
        raw_owners = source.get("RELAY_OWNER_COMPARTMENTS", "")
        owners = frozenset(
            require_compartment(item.strip()) for item in raw_owners.split(",") if item.strip()
        )
    except InvalidInputError as exc:
        raise ConfigError(
            f"RELAY_DEFAULT_COMPARTMENT / RELAY_OWNER_COMPARTMENTS: {exc.message}"
        ) from exc
    # The default compartment holds every unprefixed thread, so it is an owner
    # compartment unless the deployment opts out in so many words. Listing other
    # owner compartments does not take it off the list.
    default_is_owner = _explicit_bool(source, "RELAY_DEFAULT_COMPARTMENT_IS_OWNER", default=True)
    if not default_is_owner and not owners - {default}:
        raise ConfigError(
            "RELAY_DEFAULT_COMPARTMENT_IS_OWNER=false needs at least one other compartment "
            "in RELAY_OWNER_COMPARTMENTS: a relay with no owner compartment has no client rule"
        )
    if not default_is_owner and default in owners:
        raise ConfigError(
            "RELAY_DEFAULT_COMPARTMENT_IS_OWNER=false contradicts RELAY_OWNER_COMPARTMENTS, "
            "which lists the default compartment"
        )
    return CompartmentPolicy(default=default, owners=owners, default_is_owner=default_is_owner)


NON_OWNER_DEFAULT_WARNING = (
    "RELAY_DEFAULT_COMPARTMENT_IS_OWNER=false: the default compartment '%s' is not an owner "
    "compartment, so every thread without a '.' in its name can be granted to client tokens"
)


def default_spawn_settings_file() -> Path:
    """Path of the restrictive Claude Code settings file shipped in the package."""
    return Path(str(resources.files("claude_relay").joinpath("spawn_settings.json")))


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` file.

    Blank lines and lines starting with ``#`` are skipped. A value may be
    wrapped in one pair of matching single or double quotes. There is no
    interpolation and no ``export`` prefix.
    """
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ConfigError(f"{path.name}:{number}: expected KEY=VALUE")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _spawn_settings(source: Mapping[str, str]) -> SpawnSettings:
    enabled = _bool(source, "RELAY_SPAWN_ENABLED")
    skip_permissions = _bool(source, "RELAY_SPAWN_SKIP_PERMISSIONS")
    roots = tuple(
        Path(item).expanduser().resolve()
        for item in source.get("RELAY_SPAWN_ROOTS", "").split(os.pathsep)
        if item.strip()
    )
    settings_raw = source.get("RELAY_SPAWN_SETTINGS_FILE", "")
    settings_file = (
        Path(settings_raw).expanduser().resolve() if settings_raw else default_spawn_settings_file()
    )
    if enabled:
        if not roots:
            raise ConfigError(
                "RELAY_SPAWN_ENABLED is set but RELAY_SPAWN_ROOTS is empty: "
                "list the directories agents may be started in"
            )
        missing = [root.name for root in roots if not root.is_dir()]
        if missing:
            raise ConfigError(f"RELAY_SPAWN_ROOTS entries are not directories: {missing}")
        if not skip_permissions and not settings_file.is_file():
            raise ConfigError("RELAY_SPAWN_SETTINGS_FILE does not exist")
    return SpawnSettings(
        enabled=enabled,
        roots=roots,
        max_concurrent=_int(source, "RELAY_SPAWN_MAX_CONCURRENT", 2, minimum=1, maximum=32),
        claude_bin=source.get("RELAY_CLAUDE_BIN", "") or "claude",
        settings_file=settings_file,
        skip_permissions=skip_permissions,
    )


def _bool(source: Mapping[str, str], key: str) -> bool:
    value = source.get(key, "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{key} must be one of true/false, yes/no, on/off, 1/0")


def _explicit_bool(source: Mapping[str, str], key: str, *, default: bool) -> bool:
    """A flag whose unset or empty value means ``default``, never ``False``.

    ``_bool`` reads an empty value as false, which is right for switches that
    are off unless turned on. This one guards a protection that is on unless
    turned off, so only a spelled-out false value turns it off and anything
    unrecognised is an error rather than a guess.
    """
    value = source.get(key, "").strip().lower()
    if not value:
        return default
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{key} must be one of true/false, yes/no, on/off, 1/0")


def _int(
    source: Mapping[str, str],
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    raw = source.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer") from exc
    if value < minimum or (maximum is not None and value > maximum):
        bound = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ConfigError(f"{key} must be {bound}")
    return value
