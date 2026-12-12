"""Two rules that must not depend on how the relay happens to be configured.

* The default compartment is an owner compartment even when
  ``RELAY_OWNER_COMPARTMENTS`` lists other compartments and not it. Before
  this was fixed, ``RELAY_OWNER_COMPARTMENTS=hq`` silently took ``main`` (every
  unprefixed thread) off the owner list, and a client token could be issued
  ``read:main/*``.
* A client token's name is never also the name of another token or of an
  agent somebody else registered, because direct messages are addressed by
  name.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from claude_relay import cli
from claude_relay.auth import Principal, Scope
from claude_relay.config import ConfigError, Settings
from claude_relay.errors import ConflictError, InvalidInputError
from claude_relay.scopes import Capability, CompartmentPolicy, Right, parse_grants
from claude_relay.storage.agents import AgentRegistry
from claude_relay.tokens import TokenStore

from .conftest import OWNER_TOKEN, POLICY, AppFactory, FakeClock, auth

HQ_ONLY = {"RELAY_OWNER_COMPARTMENTS": "hq"}
OPT_OUT = {**HQ_ONLY, "RELAY_DEFAULT_COMPARTMENT_IS_OWNER": "false"}
ACME = ["read:client-acme/*", "write:client-acme/*", "threads:list", "agents:read", "agents:write"]
PROFILE = {"role": "worker", "location": "elsewhere", "model": "m"}

# Grants that reach the default compartment: the wildcard and exact unprefixed
# thread names, in each of the three rights.
DEFAULT_COMPARTMENT_GRANTS = [
    "read:main/*",
    "write:main/*",
    "direct:main/*",
    "read:inventory",
    "write:inventory",
    "direct:inventory",
    "read:client-acme",  # a bare thread name: default compartment, not client-acme
    "read:MAIN.notes",
]


def store_for(env: dict[str, str], clock: FakeClock) -> TokenStore:
    """A token store over the files, and with the policy, of the relay ``env`` describes."""
    settings = Settings.from_env(env)
    registry = AgentRegistry(settings.data_dir / "agents", clock, timedelta(seconds=300))
    return TokenStore(settings.tokens_file, clock, settings.compartments, registry)


def add_grant(store: TokenStore, name: str, grant: str) -> None:
    raw = json.loads(store._path.read_text())
    for record in raw["tokens"]:
        if record["name"] == name:
            record["grants"].append(grant)
    store._path.write_text(json.dumps(raw))


def rename(store: TokenStore, token_id: str, name: str) -> None:
    raw = json.loads(store._path.read_text())
    for record in raw["tokens"]:
        if record["id"] == token_id:
            record["name"] = name
    store._path.write_text(json.dumps(raw))


def post(client: TestClient, headers: dict[str, str], thread: str, **body: str) -> None:
    response = client.post(f"/threads/{thread}/messages", headers=headers, json=body)
    assert response.status_code == 201, response.text


# --- the default compartment is always an owner compartment --------------------


@pytest.mark.parametrize("listed", ["hq", "hq,ops", " hq , ops ,", "hq,,", "main", ""])
def test_default_compartment_stays_an_owner_compartment_whatever_is_listed(
    base_env: dict[str, str], listed: str
) -> None:
    policy = Settings.from_env({**base_env, "RELAY_OWNER_COMPARTMENTS": listed}).compartments
    assert policy.default_is_owner
    assert "main" in policy.owners
    assert policy.is_owner_compartment("main")
    expected = {item.strip() for item in listed.split(",") if item.strip()} | {"main"}
    assert policy.owners == expected


def test_policy_built_directly_keeps_the_default_as_owner() -> None:
    """The reviewer's reproduction: the class, not only the settings loader, applies the rule."""
    policy = CompartmentPolicy(default="main", owners=frozenset({"hq"}))
    assert policy.owners == {"hq", "main"}
    for grant in [*DEFAULT_COMPARTMENT_GRANTS, "read:hq/*"]:
        assert parse_grants([grant]).reaches_owner_compartment(policy), grant
    assert not parse_grants(["read:client-acme/*"]).reaches_owner_compartment(policy)
    assert not parse_grants(["read:client-acme.invoices"]).reaches_owner_compartment(policy)


@pytest.mark.parametrize("grant", DEFAULT_COMPARTMENT_GRANTS)
def test_client_cannot_be_issued_the_default_compartment_when_only_hq_is_listed(
    base_env: dict[str, str], clock: FakeClock, grant: str
) -> None:
    store = store_for({**base_env, **HQ_ONLY}, clock)
    with pytest.raises(InvalidInputError, match="owner compartment"):
        store.issue("acme-server", ["read:client-acme/*", grant], client=True, ttl=None)
    assert store.load() == []
    store.issue("hq-agent", [grant], client=False, ttl=None)  # the owner's own agents may


@pytest.mark.parametrize("grant", ["read:main/*", "read:inventory", "direct:main/*"])
def test_cli_refuses_a_client_the_default_compartment_when_only_hq_is_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    grant: str,
) -> None:
    for key in ("RELAY_OWNER_TOKEN", "RELAY_DATA_DIR", "RELAY_OWNER_COMPARTMENTS"):
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / "relay.env"
    env_file.write_text(
        f"RELAY_OWNER_TOKEN={OWNER_TOKEN}\nRELAY_DATA_DIR={tmp_path / 'data'}\n"
        "RELAY_OWNER_COMPARTMENTS=hq\n"
    )
    arguments = ["--env-file", str(env_file), "tokens", "issue", "acme-server", "--client"]
    assert cli.main([*arguments, "--grant", grant]) == 2
    assert "owner compartment" in capsys.readouterr().err
    assert not (tmp_path / "data" / "tokens.json").exists()


@pytest.mark.parametrize("grant", DEFAULT_COMPARTMENT_GRANTS)
def test_hand_edited_default_compartment_grant_is_refused_when_only_hq_is_listed(
    make_app: AppFactory,
    base_env: dict[str, str],
    clock: FakeClock,
    owner: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    grant: str,
) -> None:
    store = store_for({**base_env, **HQ_ONLY}, clock)
    record, value = store.issue("acme-server", ACME, client=True, ttl=None)
    acme = auth(value)
    with TestClient(make_app(**HQ_ONLY)) as client:
        post(client, owner, "inventory", content="every existing thread", **{"from": "owner-agent"})
        assert client.get("/whoami", headers=acme).status_code == 200
        assert client.get("/threads/inventory/messages", headers=acme).status_code == 404

        add_grant(store, "acme-server", grant)
        with caplog.at_level(logging.ERROR):
            for path in ("/whoami", "/threads", "/threads/inventory/messages", "/agents"):
                response = client.get(path, headers=acme)
                assert response.status_code == 401
                assert "every existing thread" not in response.text
        assert record.id in caplog.text
        assert "owner-compartment grant" in caplog.text


# --- the opt-out ---------------------------------------------------------------


@pytest.mark.parametrize("value", ["false", "FALSE", " False ", "no", "off", "0"])
def test_only_an_explicit_false_opts_the_default_out(base_env: dict[str, str], value: str) -> None:
    env = {**base_env, **HQ_ONLY, "RELAY_DEFAULT_COMPARTMENT_IS_OWNER": value}
    policy = Settings.from_env(env).compartments
    assert not policy.default_is_owner
    assert policy.owners == {"hq"}
    assert not policy.is_owner_compartment("main")


@pytest.mark.parametrize("value", [None, "", "   ", "true", "TRUE", "yes", "on", "1"])
def test_unset_empty_or_true_keeps_the_default_an_owner_compartment(
    base_env: dict[str, str], value: str | None
) -> None:
    env = {**base_env, **HQ_ONLY}
    if value is not None:
        env["RELAY_DEFAULT_COMPARTMENT_IS_OWNER"] = value
    policy = Settings.from_env(env).compartments
    assert policy.default_is_owner
    assert policy.owners == {"hq", "main"}


@pytest.mark.parametrize("value", ["maybe", "flase", "2", "-", "none", "null", "f", "false,true"])
def test_unparseable_opt_out_is_a_config_error_not_a_guess(
    base_env: dict[str, str], value: str
) -> None:
    env = {**base_env, **HQ_ONLY, "RELAY_DEFAULT_COMPARTMENT_IS_OWNER": value}
    with pytest.raises(ConfigError, match="RELAY_DEFAULT_COMPARTMENT_IS_OWNER must be one of"):
        Settings.from_env(env)


@pytest.mark.parametrize("listed", ["", "main", "main,hq", " , "])
def test_opt_out_needs_an_owner_compartment_and_cannot_contradict_the_list(
    base_env: dict[str, str], listed: str
) -> None:
    env = {**base_env, "RELAY_OWNER_COMPARTMENTS": listed}
    env["RELAY_DEFAULT_COMPARTMENT_IS_OWNER"] = "false"
    with pytest.raises(ConfigError, match="RELAY_DEFAULT_COMPARTMENT_IS_OWNER=false"):
        Settings.from_env(env)
    owners = frozenset(item.strip() for item in listed.split(",") if item.strip())
    with pytest.raises(ValueError, match="owner compartment"):
        CompartmentPolicy(default="main", owners=owners, default_is_owner=False)


def test_opt_out_lets_a_client_into_the_default_compartment_and_nowhere_else(
    make_app: AppFactory, base_env: dict[str, str], clock: FakeClock, owner: dict[str, str]
) -> None:
    store = store_for({**base_env, **OPT_OUT}, clock)
    with pytest.raises(InvalidInputError, match="owner compartment"):
        store.issue("acme-2", ["read:hq/*"], client=True, ttl=None)
    _, value = store.issue("acme-server", ["read:main/*"], client=True, ttl=None)
    with TestClient(make_app(**OPT_OUT)) as client:
        post(client, owner, "notes", content="open to clients here", **{"from": "owner-agent"})
        post(client, owner, "hq.plans", content="still the owner's", **{"from": "owner-agent"})
        assert client.get("/threads/notes/messages", headers=auth(value)).status_code == 200
        assert client.get("/threads/hq.plans/messages", headers=auth(value)).status_code == 404


def test_opt_out_is_warned_about_at_every_start(
    make_app: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="claude_relay.app"):
        make_app(**HQ_ONLY)
        make_app()
    assert "RELAY_DEFAULT_COMPARTMENT_IS_OWNER" not in caplog.text
    with caplog.at_level(logging.WARNING, logger="claude_relay.app"):
        make_app(**OPT_OUT)
    warnings = [r for r in caplog.records if "RELAY_DEFAULT_COMPARTMENT_IS_OWNER" in r.message]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert "'main' is not an owner compartment" in warnings[0].getMessage()


def test_token_cli_repeats_the_opt_out_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ("RELAY_OWNER_TOKEN", "RELAY_DATA_DIR", "RELAY_OWNER_COMPARTMENTS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("RELAY_DEFAULT_COMPARTMENT_IS_OWNER", raising=False)
    env_file = tmp_path / "relay.env"
    base = f"RELAY_OWNER_TOKEN={OWNER_TOKEN}\nRELAY_DATA_DIR={tmp_path / 'data'}\n"
    env_file.write_text(base + "RELAY_OWNER_COMPARTMENTS=hq\n")
    assert cli.main(["--env-file", str(env_file), "tokens", "list"]) == 0
    assert capsys.readouterr().err == ""
    env_file.write_text(
        base + "RELAY_OWNER_COMPARTMENTS=hq\nRELAY_DEFAULT_COMPARTMENT_IS_OWNER=false\n"
    )
    assert cli.main(["--env-file", str(env_file), "tokens", "list"]) == 0
    assert capsys.readouterr().err.startswith("warning: RELAY_DEFAULT_COMPARTMENT_IS_OWNER=false")


# --- neighbouring settings: nothing is skipped silently --------------------------


@pytest.mark.parametrize("listed", ["HQ", "hq ops", "hq;ops", "hq,Ops", "hq,../x", "hq,*", "hq/"])
def test_a_malformed_owner_list_is_an_error_not_a_shorter_list(
    base_env: dict[str, str], listed: str
) -> None:
    with pytest.raises(ConfigError, match="COMPARTMENT"):
        Settings.from_env({**base_env, "RELAY_OWNER_COMPARTMENTS": listed})


def test_default_compartment_named_like_a_client_compartment_is_still_the_owners(
    base_env: dict[str, str], clock: FakeClock
) -> None:
    """Pointing the default at ``client-acme`` makes that compartment the owner's, not open."""
    env = {**base_env, **HQ_ONLY, "RELAY_DEFAULT_COMPARTMENT": "client-acme"}
    assert Settings.from_env(env).compartments.owners == {"hq", "client-acme"}
    store = store_for(env, clock)
    for grant in ("read:client-acme/*", "read:client-acme.invoices", "read:notes"):
        with pytest.raises(InvalidInputError, match="owner compartment"):
            store.issue("acme-server", [grant], client=True, ttl=None)


def test_a_scoped_principal_without_grants_can_do_nothing() -> None:
    """Being the owner comes from the scope, never from the grants being unset."""
    bare = Principal(scope=Scope.TOKEN, name="visitor", token_id="tok_000000000000")
    for thread in ("notes", "hq.plans", "client-acme.general"):
        assert not bare.in_scope(thread, POLICY)
        assert not any(bare.can(right, thread, POLICY) for right in Right)
    assert not any(bare.has(capability) for capability in Capability)
    owner = Principal(scope=Scope.OWNER, name="owner", token_id="owner")
    assert owner.can(Right.READ, "hq.plans", POLICY)
    assert owner.in_scope("hq.plans", POLICY)
    assert owner.has(Capability.AGENTS_WRITE)


# --- names: a client never holds a name that belongs to someone else ------------


@pytest.fixture
def acme(token_store: TokenStore) -> tuple[str, dict[str, str]]:
    record, value = token_store.issue("acme-server", ACME, client=True, ttl=None)
    return record.id, auth(value)


def agent_file(base_env: dict[str, str], stem: str) -> Path:
    path = Path(base_env["RELAY_DATA_DIR"]) / "agents" / f"{stem}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def agent_json(identifier: str, token_id: str | None) -> str:
    stamp = "2026-03-01T00:00:00+00:00"
    record = {"identifier": identifier, **PROFILE, "first_seen": stamp, "last_seen": stamp}
    if token_id is not None:
        record["token_id"] = token_id
    return json.dumps(record)


@pytest.mark.parametrize("name", ["hq-agent", "HQ-Agent", "Hq-agent"])
def test_client_token_cannot_be_issued_the_name_of_a_registered_agent(
    client: TestClient, owner: dict[str, str], token_store: TokenStore, name: str
) -> None:
    registered = client.post(
        "/agents/register", headers=owner, json={"identifier": "hq-agent", **PROFILE}
    )
    assert registered.status_code == 200
    with pytest.raises(ConflictError, match="already an agent identifier"):
        token_store.issue(name, ACME, client=True, ttl=None)
    assert token_store.load() == []
    token_store.issue(name, ["read:hq/*"], client=False, ttl=None)  # the agent's own token


def test_an_unreadable_agent_record_still_reserves_its_name(
    base_env: dict[str, str], token_store: TokenStore
) -> None:
    agent_file(base_env, "hq-agent").write_text("{ not json")
    with pytest.raises(ConflictError, match="already an agent identifier"):
        token_store.issue("hq-agent", ACME, client=True, ttl=None)


@pytest.mark.parametrize("client_flag", [True, False])
def test_token_names_are_unique_ignoring_case(token_store: TokenStore, client_flag: bool) -> None:
    token_store.issue("hq-agent", ["read:hq/*"], client=False, ttl=None)
    grants = ACME if client_flag else ["read:hq/*"]
    for name in ("hq-agent", "HQ-Agent"):
        with pytest.raises(ConflictError, match="already exists"):
            token_store.issue(name, grants, client=client_flag, ttl=None)
    assert [record.name for record in token_store.load()] == ["hq-agent"]


@pytest.mark.parametrize("identifier", ["acme-server", "ACME-Server"])
def test_nobody_else_can_register_an_agent_under_a_client_token_name(
    client: TestClient,
    owner: dict[str, str],
    acme: tuple[str, dict[str, str]],
    audit_file: Path,
    identifier: str,
) -> None:
    token_id, headers = acme
    refused = client.post(
        "/agents/register", headers=owner, json={"identifier": identifier, **PROFILE}
    )
    assert refused.status_code == 409
    assert token_id in refused.json()["detail"]
    assert client.get(f"/agents/{identifier}", headers=owner).status_code == 404
    entries = [json.loads(line) for line in audit_file.read_text().splitlines()]
    assert {"agents.register", "conflict"} <= {
        value for entry in entries if entry["token_id"] == "owner" for value in entry.values()
    }
    assert client.get("/whoami", headers=headers).status_code == 200, "the client is unaffected"

    mine = client.post(
        "/agents/register", headers=headers, json={"identifier": "acme-server", **PROFILE}
    )
    assert mine.status_code == 200
    assert mine.json()["token_id"] == token_id
    assert client.get("/whoami", headers=headers).status_code == 200, "its own record is fine"


@pytest.mark.parametrize(
    ("stem", "content"),
    [
        ("acme-server", agent_json("acme-server", "owner")),
        ("acme-server", agent_json("acme-server", None)),
        ("acme-server", agent_json("acme-server", "tok_000000000000")),
        ("acme-server", "{ not json"),
        ("ACME-Server", agent_json("ACME-Server", "owner")),
    ],
)
def test_client_token_is_refused_while_its_name_is_an_agent_it_does_not_own(
    client: TestClient,
    owner: dict[str, str],
    acme: tuple[str, dict[str, str]],
    base_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    stem: str,
    content: str,
) -> None:
    """An owner-side agent's record appears under the client's name after the token was issued.

    The direct message is meant for that agent. The client must not read it,
    post as that name, or take over the record.
    """
    token_id, headers = acme
    message = {"content": "for my own agent", "to": "acme-server", "from": "owner-agent"}
    post(client, owner, "client-acme.general", **message)
    assert (
        "for my own agent"
        in client.get("/threads/client-acme.general/messages", headers=headers).text
    ), "before the clash the name is the client's and the message is delivered"

    record = agent_file(base_env, stem)
    record.write_text(content)
    with caplog.at_level(logging.ERROR):
        reads = [
            client.get("/threads/client-acme.general/messages", headers=headers),
            client.get("/whoami", headers=headers),
            client.get("/agents", headers=headers),
        ]
        writes = [
            client.post(
                "/threads/client-acme.general/messages", headers=headers, json={"content": "x"}
            ),
            client.post(
                "/agents/register", headers=headers, json={"identifier": "acme-server", **PROFILE}
            ),
        ]
    assert [r.status_code for r in reads + writes] == [401] * 5
    assert all("for my own agent" not in r.text for r in reads)
    assert token_id in caplog.text
    assert "agent identifier it does not own" in caplog.text
    assert record.read_text() == content, "the record was not taken over"

    record.unlink()
    assert client.get("/whoami", headers=headers).status_code == 200, "clash gone, token works"


def test_hand_edited_duplicate_name_refuses_the_client_token(
    client: TestClient,
    owner: dict[str, str],
    acme: tuple[str, dict[str, str]],
    token_store: TokenStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    token_id, headers = acme
    _, agent_value = token_store.issue("hq-agent", ["read:client-acme/*"], client=False, ttl=None)
    message = {"content": "for hq-agent", "to": "hq-agent", "from": "owner-agent"}
    post(client, owner, "client-acme.general", **message)
    assert (
        "for hq-agent"
        not in client.get("/threads/client-acme.general/messages", headers=headers).text
    )
    for clash in ("hq-agent", "HQ-Agent"):
        rename(token_store, token_id, clash)
        with caplog.at_level(logging.ERROR):
            response = client.get("/threads/client-acme.general/messages", headers=headers)
        assert response.status_code == 401
        assert "for hq-agent" not in response.text
    rename(token_store, token_id, "acme-server")
    assert token_id in caplog.text
    assert "shares its name with another token" in caplog.text
    assert client.get("/whoami", headers=auth(agent_value)).status_code == 200
    assert client.get("/whoami", headers=headers).status_code == 200, "restored"


def test_rotate_and_list_report_a_refused_client_token(
    acme: tuple[str, dict[str, str]],
    base_env: dict[str, str],
    token_store: TokenStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    token_id, _ = acme
    for key, value in base_env.items():
        monkeypatch.setenv(key, value)
    record = agent_file(base_env, "acme-server")
    record.write_text(agent_json("acme-server", "owner"))
    before = token_store.load()[0].digest
    with pytest.raises(ConflictError, match="cannot be rotated"):
        token_store.rotate(token_id)
    assert cli.main(["tokens", "rotate", token_id]) == 2
    assert "cannot be rotated" in capsys.readouterr().err
    assert token_store.load()[0].digest == before, "the value did not change"
    assert cli.main(["tokens", "list"]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith(token_id)
    reason = "it is flagged client and its name is an agent identifier it does not own"
    assert line.endswith(f"REFUSED: {reason}")

    record.unlink()
    assert cli.main(["tokens", "list"]) == 0
    assert "REFUSED" not in capsys.readouterr().out
    rotated, _ = token_store.rotate(token_id)
    assert rotated.digest != before


def test_reissuing_a_revoked_client_name_needs_its_old_agent_record_removed(
    client: TestClient,
    acme: tuple[str, dict[str, str]],
    base_env: dict[str, str],
    token_store: TokenStore,
) -> None:
    _, headers = acme
    registered = client.post(
        "/agents/register", headers=headers, json={"identifier": "acme-server", **PROFILE}
    )
    assert registered.status_code == 200
    assert len(token_store.revoke("acme-server")) == 1
    with pytest.raises(ConflictError, match="already an agent identifier"):
        token_store.issue("acme-server", ACME, client=True, ttl=None)
    agent_file(base_env, "acme-server").unlink()
    token_store.issue("acme-server", ACME, client=True, ttl=None)
