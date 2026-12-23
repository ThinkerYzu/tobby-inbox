"""A Secret Holder for tests. It follows a script, knows no secrets but the shared one, and prints what it sees.

It uses only the standard library, so it can run outside TobbyInbox's environment:

    python tests/scripted_holder.py --port 8082 --secret-file FILE --ask "Which time?" --choice 09:00

FILE holds what `--new-holder-secret` printed. Without --jobs it runs until TobbyInbox closes the connection.
"""

import argparse
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import socket


class Refused(Exception):
    """TobbyInbox did not accept this Holder, or did not prove that it knows the secret."""


def proof(secret, role, server_nonce, holder_nonce):
    text = "\n".join(("tobbyinbox-holder-1", role, server_nonce, holder_nonce))
    return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()


class HolderClient:
    """A connection to TobbyInbox. Raises Refused unless both sides prove the secret."""

    def __init__(self, port, secret, host="127.0.0.1", timeout=30):
        self.socket = socket.create_connection((host, port), timeout=timeout)
        self.lines = self.socket.makefile("rb")
        self.events = []
        self.last_id = 0
        try:
            theirs = self.read()["nonce"]
            ours = secrets.token_hex(32)
            self.send({"nonce": ours, "proof": proof(secret, "holder", theirs, ours)})
            answer = self.read()
            if not hmac.compare_digest(answer.get("proof", ""), proof(secret, "server", theirs, ours)):
                raise Refused("The server did not prove the shared secret.")
            if "error" in answer:
                raise Refused(answer["error"])
        except BaseException:
            self.close()
            raise
        self.jobs = answer["jobs"]

    def send(self, message):
        self.socket.sendall(json.dumps(message).encode() + b"\n")

    def read(self):
        try:
            line = self.lines.readline()
        except ConnectionResetError:
            line = b""
        if not line:
            raise Refused("TobbyInbox closed the connection.")
        return json.loads(line)

    def _receive(self):
        """The next message that is not a ping. Pings are answered."""
        while (message := self.read()).get("event") == "ping":
            self.send({"action": "pong"})
        return message

    def event(self):
        return self.events.pop(0) if self.events else self._receive()

    def command(self, action, **fields):
        self.last_id += 1
        self.send({"id": self.last_id, "action": action, **fields})
        while (message := self._receive()).get("id") != self.last_id:
            self.events.append(message)
        return message

    def close(self):
        self.lines.close()
        self.socket.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--secret-file", type=Path, required=True)
    parser.add_argument("--profile", choices=("agent", "temporary"), default="temporary")
    parser.add_argument("--refuse", metavar="REASON", help="refuse every job")
    parser.add_argument("--ask", metavar="QUESTION", help="ask this once in each job")
    parser.add_argument("--choice", action="append", default=[])
    parser.add_argument("--jobs", type=int, help="exit after this many jobs")
    args = parser.parse_args()

    client = HolderClient(args.port, args.secret_file.read_text().strip(), args.host, timeout=None)
    print(json.dumps({"attached": True, "jobs": client.jobs}), flush=True)
    ended = 0
    try:
        while args.jobs is None or ended < args.jobs:
            job = client.event()
            print(json.dumps(job), flush=True)
            job_id, state = job["job_id"], job["state"]
            if state == "waiting" and args.refuse:
                client.command("refuse", job_id=job_id, reason=args.refuse)
            elif state == "waiting":
                client.command("claim", job_id=job_id, profile=args.profile)
            elif state == "working" and args.ask and "answer" not in job:
                client.command("ask", job_id=job_id, text=args.ask, choices=args.choice)
            elif state == "working":
                message = f"Finished with {job['answer']}." if "answer" in job else "Finished."
                client.command("finish", job_id=job_id, outcome="done", message=message)
            elif state != "question":
                ended += 1
    except Refused as error:
        print(json.dumps({"closed": str(error)}), flush=True)
    finally:
        client.close()


if __name__ == "__main__":
    main()
