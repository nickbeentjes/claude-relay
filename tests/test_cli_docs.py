"""The command-line interface, and documentation that must match the code."""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

import pytest

from claude_relay import __version__, cli
from claude_relay.mcp.tools import ALL_TOOLS, markdown_table

ROOT = Path(__file__).resolve().parents[1]
TOKEN = secrets.token_urlsafe(32)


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


def test_token_lifecycle(env_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["--env-file", str(env_file), "tokens"]
    assert cli.main([*base, "list"]) == 0
    assert capsys.readouterr().out == "no tokens\n"

    grants = ["--grant", "read:client-acme/*", "--grant", "write:client-acme/*"]
    assert cli.main([*base, "issue", "acme-server", *grants, "--client", "--days", "7"]) == 0
    issued = capsys.readouterr().out
    first = re.search(r"token:\s+(crt_\S+)", issued)
    token_id = re.search(r"id:\s+(tok_[0-9a-f]{12})", issued)
    assert first is not None
    assert token_id is not None
    assert "client:  yes" in issued
    assert "expires: 2" in issued

    assert cli.main([*base, "issue", "listener", "--agent", "--grant", "read:main/*"]) == 0
    assert "expires: never" in capsys.readouterr().out

    assert cli.main([*base, "list"]) == 0
    listing = capsys.readouterr().out
    line = next(row for row in listing.splitlines() if row.startswith(token_id.group(1)))
    assert line.split("\t")[1:4] == [
        "acme-server",
        "client",
        "read:client-acme/*,write:client-acme/*",
    ]
    assert "last used never" in line
    assert "\tlistener\tagent\tread:main/*\t" in listing
    assert "crt_" not in listing, "list never shows a token value"

    assert cli.main([*base, "rotate", token_id.group(1)]) == 0
    rotated = capsys.readouterr().out
    second = re.search(r"token:\s+(crt_\S+)", rotated)
    assert second is not None
    assert second.group(1) != first.group(1)
    assert token_id.group(1) in rotated, "rotation keeps the id"

    assert cli.main([*base, "revoke", "acme-server"]) == 0
    assert "revoked 1 token(s)" in capsys.readouterr().out
    assert cli.main([*base, "revoke", "acme-server"]) == 0
    assert "revoked 0 token(s)" in capsys.readouterr().out

    data = env_file.parent / "data"
    stored = (data / "tokens.json").read_text()
    audit = (data / "audit.jsonl").read_text()
    for value in (first.group(1), second.group(1)):
        assert value not in stored
        assert value not in audit
    actions = [json.loads(row)["action"].split()[0] for row in audit.splitlines()]
    assert actions == ["token.issue", "token.issue", "token.rotate", "token.revoke"]


def test_list_shows_last_use_from_the_audit_log(
    env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--env-file", str(env_file), "tokens"]
    assert cli.main([*base, "issue", "listener", "--agent", "--grant", "read:main/*"]) == 0
    token_id = re.search(r"id:\s+(tok_[0-9a-f]{12})", capsys.readouterr().out)
    assert token_id is not None
    audit = env_file.parent / "data" / "audit.jsonl"
    stamp = "2026-03-01T00:00:00.000000+00:00"
    with audit.open("a") as handle:
        handle.write("not json\n[1]\n")
        handle.write(json.dumps({"ts": stamp, "token_id": token_id.group(1)}) + "\n")
    assert cli.main([*base, "list"]) == 0
    assert f"last used {stamp}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        (["issue", "bad/name", "--agent", "--grant", "read:shared"], "invalid token name"),
        (["issue", "visitor", "--agent"], "at least one grant"),
        (["issue", "visitor", "--agent", "--grant", "read:../x"], "invalid grant target"),
        (["issue", "visitor", "--agent", "--grant", "admin:shared"], "invalid grant"),
        (["issue", "visitor", "--agent", "--grant", "read:Client-Acme/*"], "invalid compartment"),
        (["issue", "visitor", "--agent", "--grant", "read:client-acme/**"], "invalid grant target"),
        (["issue", "owner", "--agent", "--grant", "read:shared"], "reserved"),
        (["issue", "visitor", "--agent", "--grant", "read:shared", "--days", "-1"], "negative"),
        (["issue", "visitor", "--grant", "read:main/*", "--client"], "owner compartment"),
        (["issue", "visitor", "--grant", "read:shared", "--client"], "owner compartment"),
        (
            ["issue", "visitor", "--agent"]
            + [x for n in range(65) for x in ("--grant", f"read:t{n}")],
            "at most 64 grants",
        ),
        (["issue", "visitor", "--grant", "read:client-acme/*"], "exactly one is required"),
        (
            ["issue", "visitor", "--grant", "read:client-acme/*", "--client", "--agent"],
            "exactly one is required",
        ),
        (["rotate", "tok_000000000000"], "no token with that id"),
    ],
)
def test_token_commands_reject_bad_input(
    env_file: Path, capsys: pytest.CaptureFixture[str], arguments: list[str], reason: str
) -> None:
    assert cli.main(["--env-file", str(env_file), "tokens", *arguments]) == 2
    error = capsys.readouterr().err
    assert error.startswith("error: ")
    assert reason in error, "refused for the reason the case is about, not another one"
    assert not (env_file.parent / "data" / "tokens.json").exists(), "nothing was issued"


def test_issue_refuses_a_duplicate_name(env_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["--env-file", str(env_file), "tokens", "issue", "visitor", "--agent"]
    base += ["--grant", "read:shared"]
    assert cli.main(base) == 0
    assert cli.main(base) == 2
    assert "already exists" in capsys.readouterr().err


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
