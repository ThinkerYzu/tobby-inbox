"""Run the app and its viewer on separate origins."""

import argparse
from contextlib import ExitStack
import errno
from importlib.util import find_spec
from ipaddress import IPv4Address
import os
import socket
import sqlite3
import sys

import uvicorn

import tobbyinbox
from tobbyinbox.scheduling import SCHEDULER_MODES
from tobbyinbox.viewer import ViewerOrigins

LOOPBACK = "127.0.0.1"


def login_id_argument(value: str) -> str:
    if not value or not value.isascii() or not value.isprintable() or ":" in value:
        raise argparse.ArgumentTypeError("Use a nonempty login ID with printable ASCII and no colon.")
    # The release Flatpak uses this launcher with a published app that predates custom IDs.
    if value != "tobbyinbox" and not hasattr(tobbyinbox, "DEFAULT_LOGIN_ID"):
        raise argparse.ArgumentTypeError("A custom login ID requires a newer app. Build from source to use it.")
    return value


def run_limit(value: str) -> int:
    limit = int(value)
    if limit < 1:
        raise argparse.ArgumentTypeError("Choose at least one concurrent run.")
    return limit


def positive_minutes(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError("use a whole number of minutes, at least 1")
    return int(value)


def add_server_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--login-id", type=login_id_argument, default=os.environ.get("TOBBYINBOX_LOGIN_ID", "tobbyinbox"),
        help="Login ID for the local web UI (defaults to tobbyinbox)",
    )
    parser.add_argument(
        "--host", type=IPv4Address, default=LOOPBACK,
        help="IPv4 address to bind both ports (default: 127.0.0.1, all interfaces: 0.0.0.0)",
    )
    parser.add_argument(
        "--advertise-host", type=IPv4Address,
        help="IPv4 address that browsers use for the app and viewer URLs",
    )
    parser.add_argument("--port", type=int, help="App port (prefers 8080 when omitted)")
    parser.add_argument("--viewer-port", type=int, help="Viewer port (prefers 8081 when omitted)")
    maintenance = parser.add_mutually_exclusive_group()
    maintenance.add_argument(
        "--backup-database", action="store_true",
        help="Back up the agent SQLite database, print its file path and exit",
    )
    maintenance.add_argument(
        "--backup-library", action="store_true",
        help="Copy the Library to a private backup directory, print its path and exit",
    )
    maintenance.add_argument(
        "--reset-personal-data", action="store_true",
        help="Clear agent datasets, profiles, conversations, to-dos, schedules, results and notifications, then exit",
    )
    maintenance.add_argument(
        "--max-concurrent-runs", type=run_limit, metavar="N",
        help="Save the maximum number of concurrent automatic runs (default 1) and exit.",
    )
    maintenance.add_argument(
        "--new-holder-secret", action="store_true",
        help="Create the secret a Secret Holder needs to connect, replacing any earlier one, print it and exit",
    )
    parser.add_argument(
        "--holder-host", type=IPv4Address,
        help="IPv4 address to bind the Secret Holder port. The connection is not encrypted (default: 127.0.0.1)",
    )
    parser.add_argument("--holder-port", type=int, help="Secret Holder port (prefers 8082 when omitted)")
    parser.add_argument(
        "--form-expiry-minutes", type=positive_minutes, metavar="N",
        help="Expire an agent's form request that no Secret Holder has taken after N minutes (default: never)",
    )
    parser.add_argument(
        "--scheduler", choices=SCHEDULER_MODES,
        help="Tick automatically with bundled ai-crontab or let an external scheduler tick.",
    )


def handle_maintenance(parser: argparse.ArgumentParser, args: argparse.Namespace) -> bool:
    if args.max_concurrent_runs is not None:
        from tobbyinbox import scheduling

        if not hasattr(scheduling, "configure_run_limit"):
            parser.error("The run limit requires a newer TobbyInbox bundle.")
        try:
            cfg = scheduling.scheduler_config(max_concurrent_runs=args.max_concurrent_runs)
        except (OSError, ValueError) as error:
            parser.exit(1, f"Could not save the scheduler limit: {error}\n")
        print(f"Maximum concurrent scheduled runs: {cfg.max_concurrent_runs}")
        return True
    if args.new_holder_secret:
        if find_spec("tobbyinbox.holder_link") is None:
            parser.error("A Secret Holder requires a newer TobbyInbox build.")
        from tobbyinbox.browser import state_path
        from tobbyinbox.holder_link import create_secret, secret_path
        from tobbyinbox.personal_data import state_lease

        try:
            with state_lease(state_path()):
                first = not secret_path(state_path()).exists()
                print(create_secret(state_path()))
        except (OSError, ValueError) as error:
            parser.exit(1, f"Could not create the Secret Holder's secret: {error}\n")
        print("Copy this secret to your Secret Holder. It is not shown again.", file=sys.stderr)
        if first:
            print("If TobbyInbox is running, restart it to open the Secret Holder port.", file=sys.stderr)
        return True
    if args.backup_library or args.backup_database:
        if find_spec("tobbyinbox.backup") is None:
            parser.error("Backup requires a bundle built from the current TobbyInbox source.")
        from tobbyinbox import backup

        if args.backup_database and not hasattr(backup, "backup_database"):
            parser.error("Database backup requires a newer TobbyInbox build.")
        try:
            print(backup.backup_database() if args.backup_database else backup.backup_library())
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.exit(1, f"Backup failed: {error}\n")
        return True
    if not args.reset_personal_data:
        return False
    if find_spec("tobbyinbox.personal_data") is None:
        parser.error("Reset requires a bundle built from the current TobbyInbox source.")
    from tobbyinbox.personal_data import reset_personal_data

    try:
        reset_personal_data()
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Could not reset personal data: {error}\n")
    print("Reset agent datasets, browser and user profiles, conversations, to-dos, scheduled tasks, results and notifications.")
    return True


def listen(port: int, host: str = LOOPBACK) -> socket.socket:
    listener = socket.socket()
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen(2048)
    except OSError:
        listener.close()
        raise
    return listener


def serve(parser: argparse.ArgumentParser, args: argparse.Namespace, *, generated_token: str | None = None) -> None:
    explicit = [port for port in (args.port, args.viewer_port, args.holder_port) if port is not None]
    if len(set(explicit)) != len(explicit) or not all(0 < port < 65536 for port in explicit):
        parser.error("Choose distinct ports between 1 and 65535.")

    if args.holder_host is not None or args.holder_port is not None:
        if find_spec("tobbyinbox.holder_link") is None:
            parser.error("A Secret Holder requires a newer TobbyInbox build.")
        from tobbyinbox.browser import state_path
        from tobbyinbox.holder_link import secret_path

        if not secret_path(state_path()).exists():
            parser.error("Create the Secret Holder's secret with --new-holder-secret first.")

    if args.advertise_host is not None and args.advertise_host.is_unspecified:
        parser.error("--advertise-host must be a reachable IPv4 address. Use the server's private IP.")
    host = str(args.host)
    advertised_host = args.advertise_host or (LOOPBACK if args.host.is_unspecified else host)
    # A Flatpak rebuilt from a published wheel can still have the older viewer.
    infer_host = (
        args.host.is_unspecified
        and args.advertise_host is None
        and hasattr(ViewerOrigins, "for_connection")
    )
    origin_host = host if infer_host else advertised_host

    endpoints = [("app", args.port, 8080), ("viewer", args.viewer_port, 8081)]
    with ExitStack() as stack:
        sockets = {}
        for name, requested_port, default_port in sorted(endpoints, key=lambda endpoint: endpoint[1] is None):
            port = default_port if requested_port is None else requested_port
            try:
                listener = listen(port, host)
            except OSError as error:
                if requested_port is not None or error.errno != errno.EADDRINUSE:
                    parser.exit(1, f"Cannot start the {name} on {host}:{port}: {error.strerror}\n")
                listener = listen(0, host)
            sockets[name] = stack.enter_context(listener)

        app_port = sockets["app"].getsockname()[1]
        viewer_port = sockets["viewer"].getsockname()[1]
        os.environ["TOBBYINBOX_APP_ORIGIN"] = f"http://{origin_host}:{app_port}"
        os.environ["TOBBYINBOX_VIEWER_ORIGIN"] = f"http://{origin_host}:{viewer_port}"
        os.environ["TOBBYINBOX_LOGIN_ID"] = args.login_id
        # Browser sessions end when the owner sets another token, but not when a new one is generated.
        if generated_token is not None:
            os.environ["TOBBYINBOX_ACCESS_TOKEN_GENERATED"] = "1"
        else:
            os.environ.pop("TOBBYINBOX_ACCESS_TOKEN_GENERATED", None)
        if args.scheduler is not None:
            os.environ["TOBBYINBOX_SCHEDULER"] = args.scheduler
        if args.form_expiry_minutes is not None:
            os.environ["TOBBYINBOX_FORM_EXPIRY_MINUTES"] = str(args.form_expiry_minutes)
        if args.holder_host is not None:
            os.environ["TOBBYINBOX_HOLDER_HOST"] = str(args.holder_host)
        if args.holder_port is not None:
            os.environ["TOBBYINBOX_HOLDER_PORT"] = str(args.holder_port)
        config = uvicorn.Config(
            "tobbyinbox.app:app", host=host, port=app_port,
            ws="websockets-sansio", proxy_headers=not infer_host, access_log=False, log_level="warning",
        )
        app_origin = f"http://{advertised_host}:{app_port}"
        print(f"Open TobbyInbox at {app_origin}/ and sign in as {args.login_id}.", flush=True)
        if infer_host:
            print(f"From another machine, open http://<server-ip>:{app_port}/.", flush=True)
        elif args.host.is_unspecified and args.advertise_host is None:
            print("For remote browser access, set --advertise-host to this machine's IPv4 address.", flush=True)
        if generated_token is not None:
            print(f"Local access token: {generated_token}", flush=True)
        uvicorn.Server(config).run(sockets=[sockets["app"], sockets["viewer"]])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_server_arguments(parser)
    args = parser.parse_args()
    if not handle_maintenance(parser, args):
        serve(parser, args)


if __name__ == "__main__":
    main()
