"""Run the app and its viewer on two local origins."""

import argparse
from contextlib import ExitStack
import os
import socket

import uvicorn

from tobbyinbox.scheduling import SCHEDULER_MODES


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--viewer-port", type=int, default=8081)
    parser.add_argument(
        "--scheduler", choices=SCHEDULER_MODES,
        help="Tick automatically with bundled ai-crontab or let an external scheduler tick.",
    )
    args = parser.parse_args()
    if args.port == args.viewer_port or not all(0 < port < 65536 for port in (args.port, args.viewer_port)):
        parser.error("Choose two distinct nonzero ports.")

    os.environ["TOBBYINBOX_APP_ORIGIN"] = f"http://127.0.0.1:{args.port}"
    os.environ["TOBBYINBOX_VIEWER_ORIGIN"] = f"http://127.0.0.1:{args.viewer_port}"
    if args.scheduler is not None:
        os.environ["TOBBYINBOX_SCHEDULER"] = args.scheduler
    config = uvicorn.Config(
        "tobbyinbox.app:app", host="127.0.0.1", port=args.port,
        ws="websockets-sansio", access_log=False, log_level="warning",
    )
    with ExitStack() as stack:
        sockets = []
        for port in (args.port, args.viewer_port):
            listener = stack.enter_context(socket.socket())
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            sockets.append(listener)
        uvicorn.Server(config).run(sockets=sockets)


if __name__ == "__main__":
    main()
