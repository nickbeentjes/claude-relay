"""Spawn gating and the exact command line. No real process is ever started."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from claude_relay.config import default_spawn_settings_file

from .conftest import OWNER_TOKEN, AppFactory


class FakeProcess:
    def __init__(self, hold: bool) -> None:
        self.returncode: int | None = None
        self.stdin_data: bytes | None = None
        self._hold = hold

    async def communicate(self, input: bytes | None = None) -> tuple[None, None]:
        self.stdin_data = input
        if self._hold:
            await asyncio.Event().wait()
        self.returncode = 0
        return None, None


class Launches:
    """Stands in for ``asyncio.create_subprocess_exec`` and records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.processes: list[FakeProcess] = []
        self.hold = False
        self.error: OSError | None = None

    async def __call__(self, *argv: str, **kwargs: Any) -> FakeProcess:
        if self.error is not None:
            raise self.error
        self.calls.append((argv, kwargs))
        self.processes.append(FakeProcess(self.hold))
        return self.processes[-1]


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> Launches:
    recorder = Launches()
    monkeypatch.setattr("claude_relay.spawn.asyncio.create_subprocess_exec", recorder)
    return recorder


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "projects" / "demo").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    return tmp_path / "projects"


@pytest.fixture
def spawn_env(root: Path) -> dict[str, str]:
    return {"RELAY_SPAWN_ENABLED": "true", "RELAY_SPAWN_ROOTS": str(root)}


def request(root: Path, **changes: object) -> dict[str, object]:
    return {
        "directory": str(root / "demo"),
        "task": "Summarise the open TODO comments.",
        "requested_by": "agent-a",
        **changes,
    }


def wait_for_state(
    client: TestClient, owner: dict[str, str], handle: str, state: str
) -> dict[str, Any]:
    for _ in range(200):
        record: dict[str, Any] = client.get(f"/spawns/{handle}", headers=owner).json()
        if record["state"] == state:
            return record
        time.sleep(0.01)
    raise AssertionError(f"spawn never reached state {state!r}")


def test_spawn_is_disabled_by_default(
    client: TestClient, owner: dict[str, str], launches: Launches, root: Path
) -> None:
    response = client.post("/spawns", headers=owner, json=request(root))
    assert response.status_code == 403
    assert "disabled" in response.json()["detail"]
    assert launches.calls == []


def test_guest_token_cannot_spawn(
    make_app: AppFactory,
    guest: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
) -> None:
    with TestClient(make_app(**spawn_env)) as client:
        assert client.post("/spawns", headers=guest, json=request(root)).status_code == 403
        assert client.post("/spawns", json=request(root)).status_code == 401
    assert launches.calls == []


def test_default_command_line_is_restricted(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
) -> None:
    with TestClient(make_app(**spawn_env)) as client:
        response = client.post("/spawns", headers=owner, json=request(root, model="haiku"))
        assert response.status_code == 202, response.text
        started = response.json()
        assert started["permission_mode"] == "restricted"
        finished = wait_for_state(client, owner, started["handle"], "finished")
        assert finished["exit_code"] == 0
        assert finished["finished_at"] is not None

    argv, kwargs = launches.calls[0]
    assert argv == (
        "claude",
        "--print",
        "--model",
        "haiku",
        "--restricted",
        "--strict-mcp-config",
        "--permission-prompts",
        "none",
        "--settings",
        str(default_spawn_settings_file()),
    )
    assert "--dangerously-skip-permissions" not in argv
    assert kwargs["cwd"] == (root / "demo").resolve()
    assert "shell" not in kwargs
    assert kwargs["start_new_session"] is True
    # The task travels on stdin: it is not on the command line and not in a shell string.
    assert launches.processes[0].stdin_data == b"Summarise the open TODO comments."


def test_child_environment_withholds_relay_secrets(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
) -> None:
    with TestClient(make_app(**spawn_env)) as client:
        assert client.post("/spawns", headers=owner, json=request(root)).status_code == 202
    env = launches.calls[0][1]["env"]
    assert env == {"PATH": "/usr/bin"}, "the RELAY_X variable from the service environment is gone"
    assert OWNER_TOKEN not in str(launches.calls[0])


def test_skip_permissions_only_with_explicit_opt_in(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = make_app(
        **spawn_env, RELAY_SPAWN_SKIP_PERMISSIONS="true", RELAY_CLAUDE_BIN="/opt/bin/claude"
    )
    assert "RELAY_SPAWN_SKIP_PERMISSIONS is set" in caplog.text
    with TestClient(app) as client:
        response = client.post("/spawns", headers=owner, json=request(root))
        assert response.json()["permission_mode"] == "skip-permissions"
    assert launches.calls[0][0] == (
        "/opt/bin/claude",
        "--print",
        "--model",
        "sonnet",
        "--dangerously-skip-permissions",
    )


@pytest.mark.parametrize(
    ("directory", "status"),
    [
        ("{tmp}/elsewhere", 403),
        ("{tmp}/projects/../elsewhere", 403),
        ("{tmp}/projects-sibling", 403),
        ("/", 403),
        ("projects/demo", 400),
        ("{tmp}/projects/missing", 400),
        ("{tmp}/projects/link", 403),
    ],
)
def test_directory_must_be_inside_a_spawn_root(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
    tmp_path: Path,
    directory: str,
    status: int,
) -> None:
    (root / "link").symlink_to(tmp_path / "elsewhere")
    body = request(root, directory=directory.format(tmp=tmp_path))
    with TestClient(make_app(**spawn_env)) as client:
        assert client.post("/spawns", headers=owner, json=body).status_code == status
    assert launches.calls == []


@pytest.mark.parametrize(
    "change",
    [
        {"model": "gpt"},
        {"requested_by": "$(id)"},
        {"requested_by": "a; rm -rf x"},
        {"name": "../x"},
        {"task": ""},
        {"extra_args": ["--dangerously-skip-permissions"]},
    ],
)
def test_spawn_input_is_validated(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
    change: dict[str, object],
) -> None:
    with TestClient(make_app(**spawn_env)) as client:
        assert (
            client.post("/spawns", headers=owner, json=request(root, **change)).status_code == 422
        )
    assert launches.calls == []


def test_task_limits(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
) -> None:
    app = make_app(**spawn_env, RELAY_MAX_MESSAGE_BYTES="64", RELAY_MAX_BODY_BYTES="65536")
    with TestClient(app) as client:
        assert (
            client.post("/spawns", headers=owner, json=request(root, task="x" * 65)).status_code
            == 413
        )
        assert (
            client.post("/spawns", headers=owner, json=request(root, task="   ")).status_code == 400
        )
    assert launches.calls == []


def test_concurrency_limit_and_listing(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
    base_env: dict[str, str],
) -> None:
    launches.hold = True
    app = make_app(**spawn_env, RELAY_SPAWN_MAX_CONCURRENT="1")
    with TestClient(app) as client:
        first = client.post("/spawns", headers=owner, json=request(root, name="review"))
        assert first.status_code == 202
        handle = first.json()["handle"]
        assert "-review-" in handle
        assert first.json()["state"] == "running"
        assert client.post("/spawns", headers=owner, json=request(root)).status_code == 429
        listing = client.get("/spawns", headers=owner).json()
        assert [(s["handle"], s["state"]) for s in listing["spawns"]] == [(handle, "running")]

        log_file = Path(base_env["RELAY_DATA_DIR"]) / "spawns" / f"{handle}.log"
        assert log_file.stat().st_mode & 0o077 == 0
        log_file.write_text("line one\nline two\n")
        assert client.get(f"/spawns/{handle}/log", headers=owner).json()["log"].endswith("two\n")
        assert (
            client.get(f"/spawns/{handle}/log?tail_bytes=4", headers=owner).json()["log"] == "two\n"
        )

    # A new relay process over the same data: the child's fate is unknown.
    with TestClient(make_app(**spawn_env)) as client:
        assert client.get(f"/spawns/{handle}", headers=owner).json()["state"] == "lost"


def test_missing_executable_is_reported_and_frees_the_slot(
    make_app: AppFactory,
    owner: dict[str, str],
    launches: Launches,
    root: Path,
    spawn_env: dict[str, str],
) -> None:
    launches.error = FileNotFoundError("claude")
    app = make_app(**spawn_env, RELAY_SPAWN_MAX_CONCURRENT="1")
    with TestClient(app) as client:
        assert client.post("/spawns", headers=owner, json=request(root)).status_code == 500
        launches.error = None
        assert client.post("/spawns", headers=owner, json=request(root)).status_code == 202


def test_unknown_handles(
    client: TestClient, owner: dict[str, str], base_env: dict[str, str]
) -> None:
    assert client.get("/spawns", headers=owner).json() == {"count": 0, "spawns": []}
    assert client.get("/spawns/spawn-none", headers=owner).status_code == 404
    assert client.get("/spawns/spawn-none/log", headers=owner).status_code == 404
    assert client.get("/spawns/..%2Fguests/log", headers=owner).status_code == 404
    spawns_dir = Path(base_env["RELAY_DATA_DIR"]) / "spawns"
    spawns_dir.mkdir(parents=True)
    (spawns_dir / "spawn-broken.json").write_text("{}")
    (spawns_dir / "spawn-nolog.json").write_text('{"handle": "spawn-nolog", "finished_at": "x"}')
    assert [s["handle"] for s in client.get("/spawns", headers=owner).json()["spawns"]] == [
        "spawn-nolog"
    ]
    assert client.get("/spawns/spawn-nolog/log", headers=owner).json()["log"] == ""
