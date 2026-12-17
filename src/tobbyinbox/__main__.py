"""Run the app and its viewer on two local origins."""

import argparse
from contextlib import ExitStack
import errno
import os
import socket

import uvicorn

from tobbyinbox.scheduling import SCHEDULER_MODES


def add_server_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", type=int, help="App port (prefers 8080 when omitted)")
    parser.add_argument("--viewer-port", type=int, help="Viewer port (prefers 8081 when omitted)")
    parser.add_argument(
        "--scheduler", choices=SCHEDULER_MODES,
        help="Tick automatically with bundled ai-crontab or let an external scheduler tick.",
    )


def listen(port: int) -> socket.socket:
    listener = socket.socket()
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(2048)
    except OSError:
        listener.close()
        raise
    return listener


def serve(parser: argparse.ArgumentParser, args: argparse.Namespace, *, generated_token: str | None = None) -> None:
    explicit = [port for port in (args.port, args.viewer_port) if port is not None]
    if len(set(explicit)) != len(explicit) or not all(0 < port < 65536 for port in explicit):
        parser.error("Choose distinct ports between 1 and 65535.")

    endpoints = [("app", args.port, 8080), ("viewer", args.viewer_port, 8081)]
    with ExitStack() as stack:
        sockets = {}
        for name, requested_port, default_port in sorted(endpoints, key=lambda endpoint: endpoint[1] is None):
            port = default_port if requested_port is None else requested_port
            try:
                listener = listen(port)
            except OSError as error:
                if requested_port is not None or error.errno != errno.EADDRINUSE:
                    parser.exit(1, f"Cannot start the {name} on 127.0.0.1:{port}: {error.strerror}\n")
                listener = listen(0)
            sockets[name] = stack.enter_context(listener)

        app_port = sockets["app"].getsockname()[1]
        viewer_port = sockets["viewer"].getsockname()[1]
        app_origin = f"http://127.0.0.1:{app_port}"
        os.environ["TOBBYINBOX_APP_ORIGIN"] = app_origin
        os.environ["TOBBYINBOX_VIEWER_ORIGIN"] = f"http://127.0.0.1:{viewer_port}"
        if args.scheduler is not None:
            os.environ["TOBBYINBOX_SCHEDULER"] = args.scheduler
        config = uvicorn.Config(
            "tobbyinbox.app:app", host="127.0.0.1", port=app_port,
            ws="websockets-sansio", access_log=False, log_level="warning",
        )
        print(f"Open TobbyInbox at {app_origin}/ and sign in as tobbyinbox.", flush=True)
        if generated_token is not None:
            print(f"Local access token: {generated_token}", flush=True)
        uvicorn.Server(config).run(sockets=[sockets["app"], sockets["viewer"]])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_server_arguments(parser)
    serve(parser, parser.parse_args())


if __name__ == "__main__":
    main()
