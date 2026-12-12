"""Entry point: `raven-mcp` serves over stdio; `raven-mcp login|status|logout` manage sign-in;
`raven-mcp serve-http` serves many users at one hosted address."""

from __future__ import annotations

import argparse
import os
import sys

from raven_mcp import cli
from raven_mcp.api import RavenApi
from raven_mcp.config import ConfigError, Settings
from raven_mcp.server import build_server


def serve() -> int:
    try:
        # Starts signed out too: the user signs in from the assistant.
        settings = Settings.from_env(allow_signed_out=True)
    except ConfigError as exc:
        # stdout is the protocol channel on stdio, so errors go to stderr.
        print(f"raven-mcp: {exc}", file=sys.stderr)
        return 2
    build_server(lambda: RavenApi(settings)).run("stdio")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="raven-mcp")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the MCP server over stdio (default)")
    p_http = sub.add_parser(
        "serve-http", help="run the MCP server over HTTP for a hosted address (OAuth bearer tokens)"
    )
    p_http.add_argument("--host", default="127.0.0.1")
    p_http.add_argument("--port", type=int, default=8080)
    p_login = sub.add_parser("login", help="sign in: approve a code in the Raven app")
    p_login.add_argument("--api-url", default=os.environ.get("RAVEN_API_URL", cli.default_api_url()))
    sub.add_parser("status", help="show who the saved session belongs to")
    sub.add_parser("logout", help="close the session on Raven and remove it here")
    args = parser.parse_args(argv)

    if args.command == "serve-http":
        # Imported here so that stdio never loads the HTTP stack.
        from raven_mcp.hosted import serve_http

        try:
            raise SystemExit(serve_http(args.host, args.port))
        except ConfigError as exc:
            print(f"raven-mcp: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
    if args.command == "login":
        raise SystemExit(cli.login(args.api_url))
    if args.command == "status":
        raise SystemExit(cli.status())
    if args.command == "logout":
        raise SystemExit(cli.logout())
    raise SystemExit(serve())


if __name__ == "__main__":
    main()
