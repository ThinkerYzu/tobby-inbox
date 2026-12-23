"""Hold the form requests agents post for the Secret Holder, in the server's memory only."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import json
import os
import secrets
from typing import Protocol
from urllib.parse import urlsplit

WAITING, WORKING, QUESTION = "waiting", "working", "question"
OPEN_STATES = (WAITING, WORKING, QUESTION)
HOLDER_OUTCOMES = ("done", "refused", "failed")
AGENT_PROFILE, TEMPORARY_PROFILE = "agent", "temporary"

WAIT_SECONDS = 45
RECONNECT_SECONDS = 60
# The most that closing a job's temporary browser and deleting its files takes.
CLEANUP_SECONDS = 10
ENDED_JOBS_KEPT = 50
MAX_URL, MAX_GOAL, MAX_DETAILS, MAX_ANSWER, MAX_MESSAGE = 2048, 1000, 4096, 2000, 2000
# One line of JSON on the private socket. It fits every text limit above, even in 4-byte characters.
SOCKET_LINE_LIMIT = 65536
EXPIRY_VARIABLE = "TOBBYINBOX_FORM_EXPIRY_MINUTES"


class RequestError(ValueError):
    """A form request cannot do what was asked. The text is safe to show to the agent."""


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    choices: tuple[str, ...] = ()


@dataclass(eq=False)
class Job:
    """One form request. Only Mailbox changes it."""

    id: str
    chat: str
    url: str
    goal: str
    details: dict
    state: str = WAITING
    profile: str | None = None
    question: Question | None = None
    answer: str | None = None
    message: str = ""
    # Set when the job ends: the Holder worked in the agent's browser, so its page must not go back.
    close_browser: bool = False
    # The job's own browser, when it was claimed with the temporary profile.
    browser: "TemporaryBrowser | None" = field(default=None, repr=False)
    ended: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    changed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    expiry: asyncio.TimerHandle | None = field(default=None, repr=False)

    @property
    def open(self) -> bool:
        return self.state in OPEN_STATES

    @property
    def claimed(self) -> bool:
        return self.state in (WORKING, QUESTION)

    async def cleaned(self) -> None:
        """Wait until nothing is left of an ended job's temporary browser. Returns at once for an open job."""
        if self.browser is not None and not self.open:
            await self.browser.closed.wait()


class TemporaryBrowser(Protocol):
    """What the mailbox and the Holder's connection need of job_browser.JobBrowser."""

    closed: asyncio.Event

    def stop(self) -> None: ...

    async def call(self, tool: str, args: dict) -> dict: ...


class Holder(Protocol):
    def job_changed(self, job: Job) -> None:
        """Called for each open job on attach, then at every change of any job. Must not block or raise."""


def check_request(url: str, goal: str, details: dict) -> None:
    """Raise RequestError unless the three can be posted as a form request."""
    try:
        target = urlsplit(url)
        valid = target.scheme in ("http", "https") and target.hostname and target.username is None
    except (ValueError, AttributeError, TypeError):
        valid = False
    if not valid or len(url) > MAX_URL:
        raise RequestError("Use an HTTP or HTTPS URL without a user name.")
    if not isinstance(goal, str) or not 1 <= len(goal) <= MAX_GOAL:
        raise RequestError(f"Describe the goal in 1 to {MAX_GOAL} characters.")
    if not isinstance(details, dict) or len(json.dumps(details, ensure_ascii=False)) > MAX_DETAILS:
        raise RequestError(f"Keep details to an object of at most {MAX_DETAILS} characters.")


def configured_expiry() -> float | None:
    """How many seconds a request may wait for a Holder, or None for no limit, from the environment."""
    value = os.environ.get(EXPIRY_VARIABLE)
    if not value:
        return None
    if not value.isdecimal() or int(value) < 1:
        raise ValueError(f"{EXPIRY_VARIABLE} must be a whole number of minutes, at least 1.")
    return int(value) * 60


class Mailbox:
    """The form requests of every chat, and the only place their state changes.

    Call it on the server's event loop. Each change is made without waiting, so a claim and a
    cancel can never both succeed. Nothing is stored: a server restart ends every job.
    """

    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.holder: Holder | None = None
        self.expiry_seconds: float | None = None
        # Starts a temporary browser at a URL. The second argument is called if it stops by itself.
        self.open_browser: Callable[[str, Callable[[], None]], TemporaryBrowser] | None = None
        self._reconnect: asyncio.TimerHandle | None = None

    @property
    def open_jobs(self) -> list[Job]:
        return [job for job in list(self.jobs.values()) if job.open]

    @property
    def claimed(self) -> Job | None:
        """The job a Holder is working on in the Main profile's browser."""
        return next((job for job in self.open_jobs if job.claimed), None)

    def open_job(self, chat: str) -> Job | None:
        return next((job for job in self.open_jobs if job.chat == chat), None)

    # Agent side. `chat` is the chat session asking, and a job of another chat looks unknown.

    def request(self, chat: str, url: str, goal: str, details: dict) -> Job:
        """Post a waiting job and offer it to the attached Holder."""
        check_request(url, goal, details)
        if current := self.open_job(chat):
            raise RequestError(f"Form request {current.id} is still open. Wait for it or cancel it first.")
        job = Job(secrets.token_hex(8), chat, url, goal, details)
        self.jobs[job.id] = job
        if self.expiry_seconds is not None:
            job.expiry = asyncio.get_running_loop().call_later(self.expiry_seconds, self._expire, job)
        self._changed(job)
        return job

    async def wait(self, chat: str, job_id: str, seconds: float = WAIT_SECONDS) -> Job:
        """Return the job at its next change, or unchanged after `seconds`.

        A job that has ended or has a question for the agent returns at once.
        """
        job = self._job(job_id, chat)
        if job.state in (WAITING, WORKING):
            try:
                async with asyncio.timeout(seconds):
                    await job.changed.wait()
            except TimeoutError:
                pass
        return job

    def answer(self, chat: str, job_id: str, question_id: str, answer: str) -> Job:
        """Give the Holder the answer to its open question and let it continue."""
        job = self._job(job_id, chat)
        if job.state != QUESTION or job.question.id != question_id:
            raise RequestError("That question is not open.")
        if not isinstance(answer, str) or not 1 <= len(answer) <= MAX_ANSWER:
            raise RequestError(f"Answer in 1 to {MAX_ANSWER} characters.")
        job.state, job.question, job.answer = WORKING, None, answer
        self._changed(job)
        return job

    def cancel(self, job_id: str, message: str, *, chat: str | None = None) -> Job:
        """Cancel an open job. One that has already ended is returned as it is."""
        job = self._job(job_id, chat)
        if job.open:
            self._end(job, "cancelled", message)
        return job

    def release_main(self) -> None:
        """Free the Main profile for another chat or the Browser tab.

        Cancels the waiting jobs. Raises RequestError, changing nothing, if a Holder has claimed one.
        """
        if self.claimed:
            raise RequestError("A form request is being filled in. Wait for it to end or cancel it in Notifications.")
        for job in self.open_jobs:
            self._end(job, "cancelled", "Another chat or the Browser tab took over the browser.")

    def gateway_lost(self, job: Job) -> None:
        """End a job because the process that owns its chat's browser has gone."""
        if job.open:
            self._end(job, "failed" if job.claimed else "cancelled", "The chat's browser connection ended.")

    # Holder side.

    def attach(self, holder: Holder) -> None:
        """Make `holder` the one Holder and give it every open job.

        A job that is already claimed was claimed before the Holder lost its connection. It continues.
        """
        if self.holder is not None:
            raise RequestError("Another Holder is attached.")
        self._stop_reconnect()
        self.holder = holder
        for job in self.open_jobs:
            holder.job_changed(job)

    def detach(self) -> None:
        """Forget the Holder. Its claimed jobs fail unless one attaches within RECONNECT_SECONDS."""
        self.holder = None
        self._stop_reconnect()
        if any(job.claimed for job in self.open_jobs):
            self._reconnect = asyncio.get_running_loop().call_later(RECONNECT_SECONDS, self.fail_claimed)

    def fail_claimed(self) -> None:
        """End every claimed job because its Holder is gone for good."""
        self._stop_reconnect()
        for job in self.open_jobs:
            if job.claimed:
                self._end(job, "failed", "The Secret Holder disconnected.")

    def _stop_reconnect(self) -> None:
        if self._reconnect is not None:
            self._reconnect.cancel()
            self._reconnect = None

    def claim(self, job_id: str, profile: str = AGENT_PROFILE) -> Job:
        """Take a waiting job. From here on another chat cannot take the browser."""
        job = self._job(job_id)
        if job.state != WAITING:
            raise RequestError("That form request is not waiting.")
        if profile not in (AGENT_PROFILE, TEMPORARY_PROFILE):
            raise RequestError("Choose the agent or the temporary profile.")
        if profile == TEMPORARY_PROFILE and self.open_browser is not None:
            try:
                job.browser = self.open_browser(job.url, lambda: self._browser_lost(job))
            except OSError as error:
                raise RequestError("The temporary browser could not start.") from error
        self._stop_expiry(job)
        job.state, job.profile = WORKING, profile
        self._changed(job)
        return job

    def refuse(self, job_id: str, reason: str) -> Job:
        """Decline a waiting job. The agent's page was not touched and goes back as it is."""
        job = self._job(job_id)
        if job.state != WAITING:
            raise RequestError("That form request is not waiting.")
        self._end(job, "refused", reason)
        return job

    def ask(self, job_id: str, text: str, choices: tuple[str, ...] = ()) -> Question:
        """Put a question to the agent. The job waits for the answer."""
        job = self._job(job_id)
        if job.state != WORKING:
            raise RequestError("That form request is not being worked on.")
        job.state, job.question = QUESTION, Question(secrets.token_hex(4), text, tuple(choices))
        job.answer = None
        self._changed(job)
        return job.question

    def finish(self, job_id: str, outcome: str, message: str) -> Job:
        """End a claimed job. With a question open, the only outcome is `failed`."""
        job = self._job(job_id)
        if outcome not in HOLDER_OUTCOMES:
            raise RequestError("Finish with done, refused or failed.")
        if not job.claimed or (job.state == QUESTION and outcome != "failed"):
            raise RequestError("That form request cannot finish now.")
        self._end(job, outcome, message)
        return job

    def _job(self, job_id: str, chat: str | None = None) -> Job:
        job = self.jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None or (chat is not None and job.chat != chat):
            raise RequestError("Unknown form request. TobbyInbox forgets them when it restarts.")
        return job

    def page(self, job_id: str) -> TemporaryBrowser:
        """The browser a claimed job's page actions go to."""
        job = self._job(job_id)
        if not job.claimed:
            raise RequestError("That form request is not being worked on.")
        if job.browser is None:
            raise RequestError("Page actions need the temporary profile. The agent's browser is not available yet.")
        return job.browser

    def _browser_lost(self, job: Job) -> None:
        if job.open:
            self._end(job, "failed", "The temporary browser could not open the page or stopped.")

    def _expire(self, job: Job) -> None:
        if job.state == WAITING:
            self._end(job, "expired", "No Holder took the request in time.")

    def _stop_expiry(self, job: Job) -> None:
        if job.expiry is not None:
            job.expiry.cancel()
            job.expiry = None

    def _end(self, job: Job, state: str, message: str) -> None:
        if not isinstance(message, str) or len(message) > MAX_MESSAGE:
            raise RequestError(f"Keep the message within {MAX_MESSAGE} characters.")
        self._stop_expiry(job)
        job.close_browser = job.claimed and job.profile == AGENT_PROFILE
        job.state, job.question, job.answer, job.message = state, None, None, message
        # The agent already has these, and only an open job needs them.
        job.details = {}
        if job.browser is not None:
            job.browser.stop()
        job.ended.set()
        self._changed(job)
        ended = [key for key, item in self.jobs.items() if not item.open]
        for key in ended[:-ENDED_JOBS_KEPT]:
            del self.jobs[key]

    def _changed(self, job: Job) -> None:
        job.changed.set()
        job.changed = asyncio.Event()
        if self.holder is not None:
            self.holder.job_changed(job)

    def agent_view(self, job: Job) -> dict:
        """What the agent may know about its job."""
        view = {"job_id": job.id, "state": job.state, "holder_attached": self.holder is not None}
        if job.question:
            view["question"] = {
                "id": job.question.id, "text": job.question.text, "choices": list(job.question.choices),
            }
        if job.message:
            view["message"] = job.message
        return view


async def serve_gateway(
    mailbox: Mailbox, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, chat: str,
    check_browser: Callable[[], None],
) -> None:
    """Serve one chat gateway's form requests until it disconnects, then end its open job.

    Requests carry an `id` that the reply repeats, because form.cancel must work while form.wait
    is pending. `check_browser` raises RuntimeError when the owner has the chat's browser.
    When a job ends, the gateway gets an `ended` event, always after the reply that named the job.
    """
    tasks: set[asyncio.Task[None]] = set()
    posted: list[Job] = []

    async def send(message: dict) -> None:
        writer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await writer.drain()

    async def act(message: dict) -> Job:
        action = message["action"]
        if action == "request":
            check_browser()
            posted.append(mailbox.request(chat, message["url"], message["goal"], message["details"]))
            return posted[-1]
        if action == "wait":
            return await mailbox.wait(chat, message["job_id"])
        if action == "answer":
            return mailbox.answer(chat, message["job_id"], message["question_id"], message["answer"])
        if action == "cancel":
            return mailbox.cancel(message["job_id"], "The agent cancelled the request.", chat=chat)
        raise RequestError("Unknown form request action.")

    async def handle(message: dict) -> None:
        job = None
        try:
            job = await act(message)
            # The agent hears of an ending only when the Holder's page is gone.
            await job.cleaned()
            reply = {"reply": mailbox.agent_view(job)}
        except (ValueError, RuntimeError) as error:
            reply = {"error": str(error)}
        except (KeyError, TypeError):
            reply = {"error": "Invalid form request."}
        try:
            await send({"id": message.get("id"), **reply})
            if job is not None and message["action"] == "request":
                await job.ended.wait()
                await job.cleaned()
                await send({"event": "ended", "job_id": job.id, "close_browser": job.close_browser})
        except OSError:
            pass  # The read loop below sees the same disconnect and ends the job.

    try:
        await send({"ready": True})
        while line := await reader.readline():
            task = asyncio.create_task(handle(json.loads(line)))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    finally:
        for job in posted:
            mailbox.gateway_lost(job)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
