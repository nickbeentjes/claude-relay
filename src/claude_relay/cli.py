"""Command-line interface: run the server and administer scoped tokens."""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import sys
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

import uvicorn

from claude_relay import __version__
from claude_relay.app import create_app
from claude_relay.audit import AuditLog
from claude_relay.config import NON_OWNER_DEFAULT_WARNING, ConfigError, Settings, load_env_file
from claude_relay.errors import RelayError
from claude_relay.mcp.tools import markdown_table
from claude_relay.storage.agents import AgentRegistry
from claude_relay.timeutil import format_timestamp, utc_now
from claude_relay.tokens import TokenRecord, TokenStore

ADMIN_ID = "admin-cli"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="claude-relay", description=__doc__)
    parser.add_argument("--version", action="version", version=f"claude-relay {__version__}")
    parser.add_argument(
        "--env-file",
        type=Path,
        help="read KEY=VALUE settings from this file; real environment variables win",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the HTTP server")
    commands.add_parser("token", help="print a new random token suitable for RELAY_OWNER_TOKEN")
    commands.add_parser("tools", help="print the MCP tool table as Markdown")

    tokens = commands.add_parser("tokens", help="issue, list, revoke and rotate scoped tokens")
    actions = tokens.add_subparsers(dest="action", required=True)
    issue = actions.add_parser("issue", help="create a token and print its value once")
    issue.add_argument("name", help="the agent or client name stamped on what the token posts")
    issue.add_argument(
        "--grant",
        action="append",
        default=[],
        metavar="GRANT",
        help="read:<target>, write:<target>, direct:<target>, threads:list, agents:read "
        "or agents:write; <target> is <compartment>/* or one thread name. Repeatable.",
    )
    issue.add_argument(
        "--client",
        action="store_true",
        help="the token is for someone outside the owner's own agents: it can never hold a "
        "grant in an owner compartment and sees only its own agent record",
    )
    issue.add_argument(
        "--agent",
        action="store_true",
        help="the token is for one of the owner's own agents. Exactly one of --client and "
        "--agent is required; there is no default.",
    )
    issue.add_argument("--days", type=int, default=0, help="lifetime in days; 0 never expires")
    actions.add_parser("list", help="show tokens: ids, names, grants, flags, last use")
    revoke = actions.add_parser("revoke", help="remove a token by id or name")
    revoke.add_argument("token", metavar="ID_OR_NAME")
    rotate = actions.add_parser("rotate", help="replace a token's value and print the new one once")
    rotate.add_argument("token", metavar="ID")
    return parser


def _load_settings(env_file: Path | None) -> Settings:
    env = dict(load_env_file(env_file)) if env_file is not None else {}
    env.update(os.environ)
    return Settings.from_env(env)


def _describe(record: TokenRecord) -> list[str]:
    expiry = format_timestamp(record.expires_at) if record.expires_at else "never"
    return [
        f"id:      {record.id}",
        f"name:    {record.name}",
        f"client:  {'yes' if record.client else 'no'}",
        f"grants:  {' '.join(record.grants)}",
        f"expires: {expiry}",
    ]


def _tokens_command(args: argparse.Namespace, settings: Settings) -> int:
    registry = AgentRegistry(settings.data_dir / "agents", utc_now, settings.active_window)
    store = TokenStore(settings.tokens_file, utc_now, settings.compartments, registry)
    audit = AuditLog(settings.audit_file, utc_now)
    if not settings.compartments.default_is_owner:
        print(
            "warning: " + NON_OWNER_DEFAULT_WARNING % settings.compartments.default, file=sys.stderr
        )
    if args.action == "issue":
        if args.client == args.agent:
            raise ConfigError(
                "say what the token is for: --client (someone outside the owner's agents) "
                "or --agent (one of the owner's own agents); exactly one is required"
            )
        if args.days < 0:
            raise ConfigError("--days cannot be negative")
        record, token = store.issue(
            args.name,
            args.grant,
            client=args.client,
            ttl=timedelta(days=args.days) if args.days else None,
        )
        audit.record(ADMIN_ID, f"token.issue {record.id}", "ok")
        print("\n".join(_describe(record)))
        print(f"token:   {token}")
        print("The token is shown once and is not stored. Send it over a private channel.")
    elif args.action == "list":
        records = store.load()
        last_used = audit.last_used()
        if not records:
            print("no tokens")
        for record in records:
            expiry = format_timestamp(record.expires_at) if record.expires_at else "never"
            columns = [
                record.id,
                record.name,
                "client" if record.client else "agent",
                ",".join(record.grants),
                f"created {format_timestamp(record.created_at)}",
                f"expires {expiry}",
                f"last used {last_used.get(record.id, 'never')}",
            ]
            reason = store.refusal_reason(record, records)
            if reason is not None:
                columns.append(f"REFUSED: {reason}")
            print("\t".join(columns))
    elif args.action == "revoke":
        removed = store.revoke(args.token)
        for record in removed:
            audit.record(ADMIN_ID, f"token.revoke {record.id}", "ok")
        print(f"revoked {len(removed)} token(s) matching {args.token}")
    else:
        record, token = store.rotate(args.token)
        audit.record(ADMIN_ID, f"token.rotate {record.id}", "ok")
        print("\n".join(_describe(record)))
        print(f"token:   {token}")
        print("The old value no longer works. The new one is shown once and is not stored.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "token":
        print(secrets.token_urlsafe(32))
        return 0
    if args.command == "tools":
        print(markdown_table())
        return 0
    try:
        settings = _load_settings(args.env_file)
        if args.command == "tokens":
            return _tokens_command(args, settings)
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
        )
        app = create_app(settings)
    except (ConfigError, RelayError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
    return 0
