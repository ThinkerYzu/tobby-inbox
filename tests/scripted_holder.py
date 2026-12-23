"""A Secret Holder for tests. It follows a script, knows no secrets but the shared one, and prints what it sees.

It uses only the standard library, so it can run outside TobbyInbox's environment:

    python tests/scripted_holder.py --port 8082 --secret-file FILE --ask "Which time?" --choice 09:00

FILE holds what `--new-holder-secret` printed. Without --jobs it runs until TobbyInbox closes the connection.
With --login FILE it signs in to a test site in the job's browser. That file is JSON:

    {"origin": "http://127.0.0.1:9000", "fields": {"user": "...", "password": "..."}, "success": "Welcome"}

`fields` maps the names of form fields to the values for them, and `success` is text on the page after sign-in.
It works the same way through a form of several pages. For a field it has no value for, it can ask the agent:

    "questions": {"time": "Which time?"}

For a drop-down it offers the choices on the page. `finished` is the message for the agent instead of "Signed in.".
"""

import argparse
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import socket
import time
from urllib.parse import urlsplit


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

    def page(self, job_id, tool, **args):
        """Run a page tool. Raises PageError with TabBraid's code if it fails, or for a blocked pop-up."""
        reply = self.command("page", job_id=job_id, tool=tool, args=args)
        if "error" in reply:
            raise PageError(reply["error"])
        if reply.get("popup_blocked"):
            raise PageError("popup_blocked")
        return reply["result"]

    def close(self):
        self.lines.close()
        self.socket.close()


class PageError(Exception):
    pass


class JobEnded(Exception):
    """The job ended while the Holder waited for an answer."""


CHOOSE = """({name, value}) => {
    const field = document.querySelector(`select[name="${CSS.escape(name)}"]`);
    field.value = value;
    field.dispatchEvent(new Event("change", {bubbles: true}));
}"""


def origin(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def choices_of(item, login):
    """The texts of a drop-down's choices, without any that shows one of the owner's values."""
    texts = [option["text"] for option in item["options"] if option["value"]]
    return [text for text in texts if not any(value in text for value in login["fields"].values())]


def ask_agent(client, job_id, text, choices):
    """Ask one question and return the answer. Events of other jobs stay for the main loop."""
    def ended(event):
        return event.get("job_id") == job_id and event["state"] not in ("working", "question")

    if "error" in client.command("ask", job_id=job_id, text=text, choices=choices):
        # The event of an ending comes before the refusal it causes.
        raise JobEnded if any(map(ended, client.events)) else PageError("question_refused")
    others = []
    try:
        while True:
            event = client.event()
            if ended(event) or event["job_id"] != job_id:
                others.append(event)
            if ended(event):
                raise JobEnded
            if event["job_id"] == job_id and "answer" in event:
                return event["answer"]
    finally:
        client.events[:0] = others


def answer_for(client, job_id, item, login):
    """The agent's answer as a value for this one field, or None if it gave none that fits.

    An answer is never read as anything but a value. For a drop-down it must be one of the choices.
    """
    text = login["questions"][item["name"]]
    if item["field"] != "select":
        return ask_agent(client, job_id, text, [])
    choices = choices_of(item, login)
    for question in (text, f"{text} Answer with one of the choices."):
        answer = ask_agent(client, job_id, question, choices)
        if answer in choices:
            return next(option["value"] for option in item["options"] if option["text"] == answer)
    return None


def sign_in(client, job_id, login):
    """Fill and submit pages until the success text shows. Returns the outcome and a message without secrets.

    Every page is checked before it is filled. All later calls name the checked document, so
    nothing is typed if the page has changed since. The new page is then checked in turn.
    """
    submitted, values = None, dict(login["fields"])
    for _ in range(100):
        try:
            info = client.page(job_id, "page.info")
            main = next((frame for frame in info["frames"] if frame["frame_id"] == "main"), None)
            if info["navigation"] or not main or not main["ready"] or main["document_id"] == submitted:
                time.sleep(0.1)
                continue
            if origin(main["url"]) != login["origin"]:
                return "refused", "The page belongs to another site."
            document = main["document_id"]
            items = client.page(job_id, "page.read", document_id=document)["items"]
            if any(login["success"] in item.get("text", "") for item in items):
                return "done", login.get("finished", "Signed in.")
            named = [item for item in items if item["type"] == "field" and "name" in item]
            unknown = next((item for item in named if item["name"] in login.get("questions", {})
                            and item["name"] not in values), None)
            if unknown:
                answer = answer_for(client, job_id, unknown, login)
                if answer is None:
                    return "failed", "The answer was not one of the choices."
                values[unknown["name"]] = answer
                # The page may have changed meanwhile, so it is checked again.
                continue
            fields = [item for item in named if item["name"] in values]
            if not fields:
                return "failed", "The page has no known field."
            for number, item in enumerate(fields):
                action = {"document_id": document, "operation_id": f"{document}-{number}"}
                value = values[item["name"]]
                if item["field"] == "select":
                    client.page(job_id, "page.evaluate", **action, script=CHOOSE,
                                args={"name": item["name"], "value": value})
                else:
                    client.page(job_id, "page.type", **action, target={"node_ref": item["node_ref"]}, text=value)
            button = next(item for item in items if item["type"] == "button")
            client.page(job_id, "page.click", document_id=document, operation_id=f"{document}-submit",
                        target={"node_ref": button["node_ref"]})
            submitted = document
        except PageError as error:
            if str(error) == "popup_blocked":
                return "refused", "This sign-in needs a pop-up window."
            if str(error) not in ("stale_document", "document_changed"):
                return "failed", f"The page could not be filled in ({error})."
    return "failed", "The sign-in did not finish."


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--secret-file", type=Path, required=True)
    parser.add_argument("--profile", choices=("agent", "temporary"), default="temporary")
    parser.add_argument("--refuse", metavar="REASON", help="refuse every job")
    parser.add_argument("--ask", metavar="QUESTION", help="ask this once in each job")
    parser.add_argument("--choice", action="append", default=[])
    parser.add_argument("--login", type=Path, metavar="FILE", help="sign in to the site this JSON file describes")
    parser.add_argument("--clear", metavar="URL", help="with --profile agent, leave the browser there instead of closing it")
    parser.add_argument("--jobs", type=int, help="exit after this many jobs")
    args = parser.parse_args()

    ending = {"ending": "clear", "url": args.clear} if args.clear else {}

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
            elif state == "working" and args.login:
                try:
                    outcome, message = sign_in(client, job_id, json.loads(args.login.read_text()))
                except JobEnded:
                    continue
                client.command("finish", job_id=job_id, outcome=outcome, message=message, **ending)
            elif state == "working":
                message = f"Finished with {job['answer']}." if "answer" in job else "Finished."
                client.command("finish", job_id=job_id, outcome="done", message=message, **ending)
            elif state != "question":
                ended += 1
    except Refused as error:
        print(json.dumps({"closed": str(error)}), flush=True)
    finally:
        client.close()


if __name__ == "__main__":
    main()
