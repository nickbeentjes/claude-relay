from __future__ import annotations

import secrets
from datetime import timedelta
from pathlib import Path

import pytest

from claude_relay.config import ConfigError, Settings, default_spawn_settings_file, load_env_file

TOKEN = secrets.token_urlsafe(32)


def test_defaults_are_loopback_and_spawn_off(tmp_path: Path) -> None:
    settings = Settings.from_env({"RELAY_OWNER_TOKEN": TOKEN, "RELAY_DATA_DIR": str(tmp_path)})
    assert settings.host == "127.0.0.1"
    assert settings.port == 8080
    assert settings.tokens_file == tmp_path.resolve() / "tokens.json"
    assert settings.audit_file == tmp_path.resolve() / "audit.jsonl"
    assert settings.compartments.default == "main"
    assert settings.compartments.owners == frozenset({"main"})
    assert settings.active_window == timedelta(minutes=5)
    assert settings.spawn.enabled is False
    assert settings.spawn.skip_permissions is False
    assert settings.spawn.settings_file == default_spawn_settings_file()
    assert settings.memory_url is None


@pytest.mark.parametrize("token", ["", "short", "has whitespace " + "x" * 32])
def test_owner_token_is_required_and_must_be_strong(token: str) -> None:
    with pytest.raises(ConfigError, match="RELAY_OWNER_TOKEN"):
        Settings.from_env({"RELAY_OWNER_TOKEN": token})


def test_from_env_reads_process_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAY_OWNER_TOKEN", TOKEN)
    monkeypatch.setenv("RELAY_PORT", "9001")
    assert Settings.from_env().port == 9001


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("RELAY_PORT", "http", "integer"),
        ("RELAY_PORT", "70000", "between 1 and 65535"),
        ("RELAY_ACTIVE_WINDOW_SECONDS", "0", ">= 1"),
        ("RELAY_MAX_MESSAGE_BYTES", "9999999", "cannot exceed"),
        ("RELAY_SPAWN_ENABLED", "maybe", "true/false"),
        ("RELAY_MEMORY_URL", "ftp://memory.example", "http://"),
    ],
)
def test_invalid_values_are_rejected(key: str, value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        Settings.from_env({"RELAY_OWNER_TOKEN": TOKEN, key: value})


def test_spawn_requires_existing_roots(tmp_path: Path) -> None:
    env = {"RELAY_OWNER_TOKEN": TOKEN, "RELAY_SPAWN_ENABLED": "true"}
    with pytest.raises(ConfigError, match="RELAY_SPAWN_ROOTS is empty"):
        Settings.from_env(env)
    with pytest.raises(ConfigError, match="not directories"):
        Settings.from_env({**env, "RELAY_SPAWN_ROOTS": str(tmp_path / "missing")})
    with pytest.raises(ConfigError, match="RELAY_SPAWN_SETTINGS_FILE"):
        Settings.from_env(
            {
                **env,
                "RELAY_SPAWN_ROOTS": str(tmp_path),
                "RELAY_SPAWN_SETTINGS_FILE": str(tmp_path / "none.json"),
            }
        )
    settings = Settings.from_env({**env, "RELAY_SPAWN_ROOTS": str(tmp_path)})
    assert settings.spawn.roots == (tmp_path.resolve(),)


def test_shipped_spawn_settings_file_exists_and_is_read_only() -> None:
    import json

    permissions = json.loads(default_spawn_settings_file().read_text())["permissions"]
    assert permissions["allow"] == ["Read", "Glob", "Grep"]
    assert {"Bash", "Edit", "Write", "WebFetch"} <= set(permissions["deny"])


def test_load_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / "relay.env"
    env_file.write_text("# comment\n\nRELAY_PORT=9000\nRELAY_HOST = '127.0.0.1'\nEMPTY=\n")
    assert load_env_file(env_file) == {"RELAY_PORT": "9000", "RELAY_HOST": "127.0.0.1", "EMPTY": ""}
    env_file.write_text("not a pair\n")
    with pytest.raises(ConfigError, match=r"relay\.env:1"):
        load_env_file(env_file)


def test_env_example_documents_exactly_the_variables_the_code_reads() -> None:
    import re

    root = Path(__file__).resolve().parents[1]
    documented = set(re.findall(r"^#?(RELAY_[A-Z_]+)=", (root / ".env.example").read_text(), re.M))
    read_by_code = set(
        re.findall(r'"(RELAY_[A-Z_]+)"', (root / "src/claude_relay/config.py").read_text())
    )
    assert documented == read_by_code
