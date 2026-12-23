"""Let one Secret Holder, a separate program, attach over TCP and take form requests."""

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
import errno
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
from tempfile import NamedTemporaryFile

from tobbyinbox.holder_page import HOLDER_TOOLS, BrowserLost
from tobbyinbox.mailbox import SOCKET_LINE_LIMIT, Job, Mailbox, PageAccess, RequestError

logger = logging.getLogger(__name__)

HOST_VARIABLE, PORT_VARIABLE = "TOBBYINBOX_HOLDER_HOST", "TOBBYINBOX_HOLDER_PORT"
DEFAULT_HOST, PREFERRED_PORT = "127.0.0.1", 8082

SERVER, HOLDER = "server", "holder"
HANDSHAKE_SECONDS, HANDSHAKE_LINE, MAX_UNVERIFIED = 10, 1024, 16
PING_SECONDS, PONG_SECONDS = 15, 5
# A Holder that stops reading is dropped once this much is waiting for it. One page result can have 3 MiB.
MAX_UNSENT = 8 << 20


def secret_path(state: Path) -> Path:
    return state / "holder-secret"


def create_secret(state: Path) -> str:
    """Save a new shared secret in place of the old one and return it for the owner to copy."""
    secret = secrets.token_urlsafe(32)
    with NamedTemporaryFile("w", dir=state, prefix=".holder-secret-", delete=False) as output:
        temporary = Path(output.name)  # Created with mode 0600.
        try:
            output.write(secret + "\n")
            output.flush()
            os.fsync(output.fileno())
            temporary.replace(secret_path(state))
        finally:
            temporary.unlink(missing_ok=True)
    return secret


def load_secret(state: Path) -> str | None:
    """The shared secret, or None when there is none or its file is unusable. Never raises."""
    try:
        secret = secret_path(state).read_text("ascii").strip()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        secret = ""
    if len(secret) < 32:
        logger.error("The Secret Holder's shared secret file is unusable. Create a new secret.")
        return None
    return secret


def proof(secret: str, role: str, server_nonce: str, holder_nonce: str) -> str:
    """What `role` sends to show that it knows the secret, for this one connection.

    The role is covered, so neither side can send back an answer it received.
    """
    text = "\n".join(("tobbyinbox-holder-1", role, server_nonce, holder_nonce))
    return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()


def _parse(line: bytes) -> dict:
    """Read one JSON object. Raises ValueError for anything else, including text UTF-8 cannot carry."""
    try:
        message = json.loads(line)
        json.dumps(message, ensure_ascii=False).encode()
    except RecursionError as error:
        raise ValueError("nested too deeply") from error
    if not isinstance(message, dict) or not line.endswith(b"\n"):
        raise ValueError("not one JSON object on a line")
    return message


class HolderConnection:
    """One verified Holder. The mailbox tells it about jobs, and it sends commands back."""

    def __init__(
        self, mailbox: Mailbox, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, secret: str,
    ) -> None:
        self.mailbox = mailbox
        self.reader = reader
        self.writer = writer
        self.secret = secret
        self._heard = asyncio.Event()
        self._slow: set[asyncio.Task[None]] = set()

    def send(self, message: dict) -> None:
        if self.writer.transport.is_closing():
            return
        self.writer.write(json.dumps(message, ensure_ascii=False).encode("utf-8", "replace") + b"\n")
        if self.writer.transport.get_write_buffer_size() > MAX_UNSENT:
            self.drop()

    def drop(self) -> None:
        self.writer.transport.abort()

    def job_changed(self, job: Job) -> None:
        message = {
            "event": "job", "job_id": job.id, "state": job.state, "profile": job.profile,
            "url": job.url, "goal": job.goal, "details": job.details,
        }
        if job.question:
            message["question_id"] = job.question.id
        if job.answer is not None:
            message["answer"] = job.answer
        if job.message:
            message["message"] = job.message
        self.send(message)

    async def answers_ping(self) -> bool:
        """Whether the Holder sends anything within PONG_SECONDS of a ping."""
        self._heard.clear()
        self.send({"event": "ping"})
        try:
            async with asyncio.timeout(PONG_SECONDS):
                await self._heard.wait()
        except TimeoutError:
            return False
        return True

    async def keep_checking(self, state: Path) -> None:
        """Drop the Holder when it stops answering or the owner has replaced its secret."""
        while True:
            await asyncio.sleep(PING_SECONDS)
            if load_secret(state) != self.secret or not await self.answers_ping():
                self.drop()
                return

    async def serve_commands(self) -> None:
        while line := await self.reader.readline():
            self._heard.set()
            reply = self._run(line)
            if reply is not None:
                self.send(reply)

    def _reply_later(self, number: object, slow: Awaitable[dict]) -> None:
        """Send a command's reply when `slow` has it, so that a long page action holds up nothing else.

        It goes on if the Holder disconnects. One that comes back asks operation.status what happened.
        """
        async def finish() -> None:
            self.send({"id": number, **await slow})

        self._slow.add(task := asyncio.create_task(finish()))
        task.add_done_callback(self._slow.discard)

    def _run(self, line: bytes) -> dict | None:
        """Carry out one command and return the reply, or None if it comes later or not at all.

        Error texts never repeat what the Holder sent. A page result can, and goes only to the Holder.
        """
        number = None
        try:
            command = _parse(line)
            number = command.get("id")
            if command["action"] == "pong":
                return None
            reply = self._act(command)
            if not isinstance(reply, dict):
                self._reply_later(number, reply)
                return None
            return {"id": number, "ok": True, **reply}
        except RequestError as error:
            return {"id": number, "error": str(error)}
        except (KeyError, TypeError, ValueError):
            return {"id": number, "error": "Invalid command."}

    def _act(self, command: dict) -> dict | Awaitable[dict]:
        action, job_id = command["action"], command["job_id"]
        if action == "claim":
            self.mailbox.claim(job_id, command["profile"])
        elif action == "refuse":
            self.mailbox.refuse(job_id, command["reason"])
        elif action == "ask":
            text, choices = command["text"], command.get("choices", [])
            if not isinstance(choices, list) or not all(isinstance(item, str) for item in (text, *choices)):
                raise TypeError("question")
            return {"question_id": self.mailbox.ask(job_id, text, tuple(choices)).id}
        elif action == "finish":
            ending = command.get("ending", "close")
            if ending not in ("close", "clear"):
                raise RequestError("End with close or clear.")
            clear_url = command["url"] if ending == "clear" else None
            return self._finished(self.mailbox.finish(job_id, command["outcome"], command["message"], clear_url))
        elif action == "page":
            tool, args = command["tool"], command["args"]
            if not isinstance(args, dict):
                raise TypeError("arguments")
            if not isinstance(tool, str) or tool not in HOLDER_TOOLS:
                raise RequestError("Unknown page tool.")
            return self._page(self.mailbox.page(job_id), tool, args)
        else:
            raise RequestError("Unknown command.")
        return {}

    async def _finished(self, job: Job) -> dict:
        await job.cleaned()
        return {"ok": True}

    async def _page(self, browser: PageAccess, tool: str, args: dict) -> dict:
        try:
            return await browser.call(tool, args)
        except BrowserLost:
            return {"error": "The job's browser has closed."}


class HolderLink:
    """Accepts connections, verifies them, and keeps at most one attached to the mailbox."""

    def __init__(self, mailbox: Mailbox, state: Path) -> None:
        self.mailbox = mailbox
        self.state = state
        self.attached: HolderConnection | None = None
        self._attaching = asyncio.Lock()
        self._unverified = 0
        self._tasks: set[asyncio.Task[None]] = set()

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._tasks.add(task := asyncio.current_task())
        try:
            if self._unverified >= MAX_UNVERIFIED:
                return
            self._unverified += 1
            try:
                verified = await self._verify(reader, writer)
            finally:
                self._unverified -= 1
            if verified is None:
                peer = writer.get_extra_info("peername")
                logger.warning("Refused a Secret Holder connection from %s.", peer[0] if peer else "unknown")
                return
            secret, own_proof = verified
            await self._serve(HolderConnection(self.mailbox, reader, writer, secret), own_proof)
        except (OSError, ValueError):
            pass  # The connection broke, or a line was too long. Neither is worth more than closing it.
        finally:
            writer.close()
            self._tasks.discard(task)

    async def _verify(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> tuple[str, str] | None:
        """Return the secret the Holder proved and the server's own proof, or None if it did not.

        The Holder goes first. Until it has proved the secret it gets nothing but a random number.
        """
        nonce = secrets.token_hex(32)
        writer.write(json.dumps({"tobbyinbox_holder": 1, "nonce": nonce}).encode() + b"\n")
        try:
            async with asyncio.timeout(HANDSHAKE_SECONDS):
                line = await reader.readline()
            if len(line) > HANDSHAKE_LINE:
                return None
            answer = _parse(line)
            theirs, given = answer["nonce"], answer["proof"]
            if not (isinstance(theirs, str) and 32 <= len(theirs) <= 128 and isinstance(given, str)):
                return None
        except (KeyError, ValueError, TimeoutError):
            return None
        secret = load_secret(self.state)
        if secret is None:
            return None
        if not hmac.compare_digest(proof(secret, HOLDER, nonce, theirs).encode(), given.encode()):
            return None
        return secret, proof(secret, SERVER, nonce, theirs)

    async def _serve(self, connection: HolderConnection, own_proof: str) -> None:
        async with self._attaching:
            if self.attached is not None:
                if await self.attached.answers_ping():
                    connection.send({"proof": own_proof, "error": "Another Holder is attached."})
                    return
                # It may have left by itself during the ping.
                if self.attached is not None:
                    self._detach(self.attached)
            # The list tells a returning Holder which of its jobs ended while it was away.
            connection.send({"proof": own_proof, "jobs": [job.id for job in self.mailbox.open_jobs]})
            self.attached = connection
            self.mailbox.attach(connection)
        checking = asyncio.create_task(connection.keep_checking(self.state))
        try:
            await connection.serve_commands()
        finally:
            checking.cancel()
            self._detach(connection)

    def _detach(self, connection: HolderConnection) -> None:
        if self.attached is connection:
            self.attached = None
            connection.drop()
            self.mailbox.detach()

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.mailbox.fail_claimed()


@asynccontextmanager
async def holder_lifespan(mailbox: Mailbox, state: Path) -> AsyncIterator[tuple[str, int] | None]:
    """Listen for a Holder while the server runs, and yield the address.

    Without a shared secret nobody could attach, so no port is opened.
    """
    if not secret_path(state).exists():
        yield None
        return
    host = os.environ.get(HOST_VARIABLE) or DEFAULT_HOST
    port = os.environ.get(PORT_VARIABLE)
    link = HolderLink(mailbox, state)
    try:
        server = await asyncio.start_server(
            link.accept, host, int(port) if port else PREFERRED_PORT, limit=SOCKET_LINE_LIMIT,
        )
    except OSError as error:
        if port or error.errno != errno.EADDRINUSE:
            raise
        server = await asyncio.start_server(link.accept, host, 0, limit=SOCKET_LINE_LIMIT)
    address = server.sockets[0].getsockname()
    print(f"A Secret Holder can connect to {address[0]}:{address[1]}.", flush=True)
    if not address[0].startswith("127."):
        print("That connection is not encrypted. Use it only on a network you trust.", flush=True)
    try:
        yield address
    finally:
        server.close()
        await link.close()
        await server.wait_closed()
