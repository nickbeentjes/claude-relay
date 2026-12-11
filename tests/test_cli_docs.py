"""The command-line interface, and documentation that must match the code."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from claude_relay import __version__, cli
from claude_relay.mcp.tools import ALL_TOOLS, markdown_table

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "cli-test-token-0123456789abcdefghij"


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("RELAY_OWNER_TOKEN", "RELAY_DATA_DIR", "RELAY_PORT"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "relay.env"
    path.write_text(
        f"RELAY_OWNER_TOKEN={TOKEN}\nRELAY_DATA_DIR={tmp_path / 'data'}\nRELAY_PORT=9000\n"
    )
    return path


def test_token_command_prints_a_usable_token(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["token"]) == 0
    assert len(capsys.readouterr().out.strip()) >= 32


def test_guest_lifecycle(env_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["--env-file", str(env_file), "guest"]
    assert cli.main([*base, "list"]) == 0
    assert capsys.readouterr().out == "no guests\n"
    assert cli.main([*base, "add", "visitor", "--threads", "shared, design", "--days", "0"]) == 0
    added = capsys.readouterr().out
    token = re.search(r"token:\s+(crg_\S+)", added)
    assert token is not None
    assert "expires: never" in added
    assert cli.main([*base, "add", "brief", "--threads", "shared"]) == 0
    capsys.readouterr()
    assert cli.main([*base, "list"]) == 0
    listing = capsys.readouterr().out
    assert "visitor\tshared,design\texpires never" in listing
    assert "brief\tshared\texpires 2" in listing
    assert token.group(1) not in listing
    assert cli.main([*base, "revoke", "visitor"]) == 0
    assert "revoked 1 token(s)" in capsys.readouterr().out


@pytest.mark.parametrize(
    "arguments",
    [
        ["add", "bad/name", "--threads", "shared"],
        ["add", "visitor", "--threads", "../x"],
        ["add", "visitor", "--threads", ","],
        ["add", "x" * 59, "--threads", "shared"],
        ["add", "visitor", "--threads", "shared", "--days", "-1"],
    ],
)
def test_guest_add_rejects_bad_input(
    env_file: Path, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    assert cli.main(["--env-file", str(env_file), "guest", *arguments]) == 2
    assert capsys.readouterr().err.startswith("error: ")


def test_serve_refuses_to_start_without_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RELAY_OWNER_TOKEN", raising=False)
    monkeypatch.setattr(
        "claude_relay.cli.uvicorn.run", lambda *_, **__: pytest.fail("server must not start")
    )
    assert cli.main(["serve"]) == 2
    assert "RELAY_OWNER_TOKEN" in capsys.readouterr().err


def test_serve_uses_configured_host_and_port_and_env_overrides_file(
    env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: dict[str, object] = {}
    monkeypatch.setattr(
        "claude_relay.cli.uvicorn.run", lambda app, **kwargs: started.update(kwargs, app=app)
    )
    monkeypatch.setattr("claude_relay.cli.logging.basicConfig", lambda **_: None)
    monkeypatch.setenv("RELAY_PORT", "9100")
    assert cli.main(["--env-file", str(env_file), "serve"]) == 0
    assert (started["host"], started["port"]) == ("127.0.0.1", 9100)


def test_module_entry_point(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import runpy

    monkeypatch.setattr("sys.argv", ["claude-relay", "tools"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module("claude_relay", run_name="__main__")
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == markdown_table()


def test_readme_tool_table_is_generated_from_the_registry() -> None:
    readme = (ROOT / "README.md").read_text()
    block = re.search(r"<!-- tools:start -->\n(.*?)\n<!-- tools:end -->", readme, re.DOTALL)
    assert block is not None, "README.md is missing the tool table markers"
    assert block.group(1) == markdown_table(), "run `claude-relay tools` and update README.md"
    assert len(ALL_TOOLS) == 8


def test_version_is_consistent() -> None:
    assert f'version = "{__version__}"' in (ROOT / "pyproject.toml").read_text()


def test_review_notes_cite_tests_that_exist() -> None:
    """Every `test_...` name mentioned in docs/REVIEW.md is a real test."""
    cited = set(re.findall(r"`(test_[a-z0-9_]+)`", (ROOT / "docs" / "REVIEW.md").read_text()))
    defined = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        defined |= set(re.findall(r"def (test_[a-z0-9_]+)\(", path.read_text()))
    assert cited, "REVIEW.md should cite tests"
    assert cited <= defined, f"REVIEW.md cites unknown tests: {sorted(cited - defined)}"
