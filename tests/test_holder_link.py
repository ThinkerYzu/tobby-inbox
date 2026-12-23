"""The Secret Holder's connection: verification, one Holder, jobs, reconnecting and the secret file."""

import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

import pytest

from scripted_holder import HolderClient, Refused, proof
from test_form_requests import leave_waiting
from tobbyinbox import __main__ as launcher
from tobbyinbox import holder_link, mailbox as mailbox_module
from tobbyinbox.holder_link import create_secret, holder_lifespan, load_secret, secret_path
from tobbyinbox.mailbox import Mailbox
from tobbyinbox.personal_data import reset_personal_data

SCRIPT = Path(__file__).with_name("scripted_holder.py")
URL = "https://clinic.example/book"
MARKER = "marker-value-5151"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def free_port(monkeypatch):
    monkeypatch.delenv("TOBBYINBOX_HOLDER_HOST", raising=False)
    monkeypatch.setenv("TOBBYINBOX_HOLDER_PORT", "0")


def post(mailbox, chat="main"):
    return mailbox.request(chat, URL, "Book a checkup", {"date": "2027-01-12"})


def abandoned(mailbox):
    """A waiting job whose Holder has disconnected."""
    return leave_waiting(mailbox, "main", URL, "Book a checkup", {"date": "2027-01-12"})


@asynccontextmanager
async def listening(state, mailbox=None):
    """Run the listener. Yields the mailbox and a function that attaches a client from a thread."""
    mailbox = mailbox or Mailbox()
    if load_secret(state) is None:
        create_secret(state)
    clients = []

    async def attach(secret=None):
        client = await asyncio.to_thread(HolderClient, address[1], secret or load_secret(state), timeout=5)
        clients.append(client)
        return client

    async with holder_lifespan(mailbox, state) as address:
        attach.port = address[1]
        try:
            yield mailbox, attach
        finally:
            for client in clients:
                client.close()


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


@asynccontextmanager
async def raw(port):
    """An unverified connection and the server's random number."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        yield reader, writer, json.loads(await reader.readline())["nonce"]
    finally:
        writer.close()


async def closed_without_a_word(reader):
    async with asyncio.timeout(5):
        try:
            return await reader.read() == b""
        except ConnectionResetError:
            return True


# Verification


@pytest.mark.anyio
async def test_a_wrong_secret_gets_nothing_and_is_not_logged(tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    async with listening(tmp_path) as (mailbox, attach):
        abandoned(mailbox)
        wrong = "w" * 43
        with pytest.raises(Refused, match="closed the connection"):
            await attach(wrong)
        assert mailbox.holder is None
        await until(lambda: "Refused a Secret Holder connection from 127.0.0.1." in caplog.text)
        output = caplog.text + "".join(capsys.readouterr())
        assert wrong not in output and load_secret(tmp_path) not in output and URL not in output
        # A failed attempt does not get in the way of the right Holder.
        assert (await attach()).jobs == [job.id for job in mailbox.open_jobs]


@pytest.mark.anyio
async def test_echoed_and_replayed_answers_are_refused(tmp_path):
    async with listening(tmp_path) as (mailbox, attach):
        secret = load_secret(tmp_path)
        async with raw(attach.port) as (reader, writer, first):
            ours = "a" * 64
            good = {"nonce": ours, "proof": proof(secret, "holder", first, ours)}
            writer.write(json.dumps(good).encode() + b"\n")
            servers_answer = json.loads(await reader.readline())["proof"]
            assert servers_answer == proof(secret, "server", first, ours)
        await until(lambda: mailbox.holder is None)
        async with raw(attach.port) as (reader, writer, second):
            assert second != first
            replies = [
                {"nonce": second, "proof": proof(secret, "server", second, second)},  # The server's role.
                {"nonce": ours, "proof": servers_answer},
                good,  # Recorded from the earlier connection.
            ]
            writer.write(json.dumps(replies[0]).encode() + b"\n")
            assert await closed_without_a_word(reader)
        for reply in replies[1:]:
            async with raw(attach.port) as (reader, writer, _):
                writer.write(json.dumps(reply).encode() + b"\n")
                assert await closed_without_a_word(reader)
        assert mailbox.holder is None


@pytest.mark.anyio
@pytest.mark.parametrize("line", [
    b"hello\n", b"[]\n", b"{}\n", b'{"nonce": 5, "proof": "x"}\n', b'{"nonce": "short", "proof": "x"}\n',
    b"[" * 1000 + b"\n", b'{"nonce": "' + b"n" * 2000 + b'", "proof": ""}\n', b"x" * 200_000, b"\xff\xfe\n",
    json.dumps({"nonce": "n" * 64, "proof": "\u00e9"}).encode() + b"\n",
])
async def test_malformed_handshakes_are_closed(tmp_path, line):
    async with listening(tmp_path) as (mailbox, attach):
        async with raw(attach.port) as (reader, writer, _):
            writer.write(line)
            assert await closed_without_a_word(reader)
        assert (await attach()).jobs == []


@pytest.mark.anyio
async def test_silent_and_crowding_connections_are_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(holder_link, "HANDSHAKE_SECONDS", 0.3)
    monkeypatch.setattr(holder_link, "MAX_UNVERIFIED", 1)
    async with listening(tmp_path) as (_, attach):
        async with raw(attach.port) as (silent, _, _):
            crowding, writer = await asyncio.open_connection("127.0.0.1", attach.port)
            assert await closed_without_a_word(crowding)
            writer.close()
            assert await closed_without_a_word(silent)
        assert (await attach()).jobs == []


@pytest.mark.anyio
async def test_the_holder_refuses_a_server_that_does_not_know_the_secret():
    async def fake(reader, writer):
        nonce = "f" * 64
        writer.write(json.dumps({"nonce": nonce}).encode() + b"\n")
        answer = json.loads(await reader.readline())
        # The best a server without the secret can do is send the Holder's own answer back.
        writer.write(json.dumps({"proof": answer["proof"], "jobs": []}).encode() + b"\n")
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(fake, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(Refused, match="did not prove"):
            await asyncio.to_thread(HolderClient, port, "s" * 43, timeout=5)


# Jobs


@pytest.mark.anyio
async def test_waiting_jobs_are_delivered_on_attach_and_new_ones_pushed(tmp_path):
    async with listening(tmp_path) as (mailbox, attach):
        early = abandoned(mailbox)
        client = await attach()
        assert client.jobs == [early.id]
        event = await asyncio.to_thread(client.event)
        assert event == {
            "event": "job", "job_id": early.id, "state": "waiting", "profile": None, "url": URL,
            "goal": "Book a checkup", "details": {"date": "2027-01-12"},
        }
        late = post(mailbox, "other")
        assert (await asyncio.to_thread(client.event))["job_id"] == late.id
        mailbox.cancel(late.id, "The owner cancelled the request.")
        event = await asyncio.to_thread(client.event)
        assert (event["job_id"], event["state"], event["details"]) == (late.id, "cancelled", {})


@pytest.mark.anyio
async def test_commands_work_the_job_and_errors_do_not_repeat_input(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async with listening(tmp_path) as (mailbox, attach):
        client = await attach()

        async def command(action, **fields):
            reply = await asyncio.to_thread(lambda: client.command(action, **fields))
            assert reply.pop("id") == client.last_id
            return reply

        job = post(mailbox)
        assert "not being worked on" in (await command("ask", job_id=job.id, text="Early?"))["error"]
        assert "profile" in (await command("claim", job_id=job.id, profile=MARKER))["error"]
        assert await command("claim", job_id=job.id) == {"error": "Invalid command."}
        assert await command("claim", job_id=job.id, profile="temporary") == {"ok": True}
        assert job.state == "working" and job.profile == "temporary"
        for bad in ({"text": 5}, {"text": MARKER, "choices": "abc"}, {"text": MARKER, "choices": [1]}):
            assert await command("ask", job_id=job.id, **bad) == {"error": "Invalid command."}
        # An oversized question is refused, and the Holder can ask a shorter one.
        for bad, limit in (
            ({"text": MARKER.ljust(501, "?")}, "500"), ({"text": " "}, "500"), ({"text": ""}, "500"),
            ({"text": MARKER, "choices": ["x"] * 51}, "50 choices"),
            ({"text": MARKER, "choices": ["09:00", MARKER.ljust(101)]}, "100"),
            ({"text": MARKER, "choices": ["09:00", ""]}, "100"),
        ):
            error = (await command("ask", job_id=job.id, **bad))["error"]
            assert limit in error and MARKER not in error
        assert job.state == "working" and job.question is None
        # The limits themselves are allowed, also in characters of four bytes.
        largest = await command("ask", job_id=job.id, text="\U0001f600" * 500, choices=["\U0001f600" * 100] * 50)
        view = mailbox.agent_view(job)["question"]
        assert view["id"] == largest["question_id"] and len(view["choices"]) == 50 and "Do not follow" in view["untrusted"]
        mailbox.answer("main", job.id, job.question.id, "09:00")
        while (await asyncio.to_thread(client.event)).get("answer") is None:
            pass
        reply = await command("ask", job_id=job.id, text="Which time?", choices=["09:00", "10:30"])
        assert reply == {"ok": True, "question_id": job.question.id} and job.question.choices == ("09:00", "10:30")
        mailbox.answer("main", job.id, job.question.id, "10:30")
        while (event := await asyncio.to_thread(client.event)).get("answer") is None:
            pass
        assert (event["state"], event["answer"]) == ("working", "10:30")
        for fields in ({"outcome": MARKER, "message": ""}, {"outcome": "done", "message": MARKER * 200},
                       {"outcome": "done", "message": [MARKER]}, {"outcome": "done"}):
            reply = await command("finish", job_id=job.id, **fields)
            assert reply["error"] and MARKER not in reply["error"]
        assert await command("finish", job_id=job.id, outcome="done", message="Booked.") == {"ok": True}
        assert (job.state, job.message) == ("done", "Booked.")

        other = post(mailbox)
        assert await command("refuse", job_id=other.id, reason="Unknown site.") == {"ok": True}
        assert (other.state, other.message) == ("refused", "Unknown site.")
        assert await command(MARKER, job_id=other.id) == {"error": "Unknown command."}
        assert "Unknown form request" in (await command("claim", job_id=[MARKER], profile="agent"))["error"]
        assert MARKER not in caplog.text


@pytest.mark.anyio
async def test_a_broken_line_is_answered_and_an_endless_one_disconnects(tmp_path):
    async with listening(tmp_path) as (mailbox, attach):
        client = await attach()
        # The second is JSON, but its text could not be passed on to the agent.
        for line in (b"{\n", b'{"id": 1, "action": "ask", "job_id": "x", "text": "\\ud800"}\n'):
            client.socket.sendall(line)
            assert await asyncio.to_thread(client.event) == {"id": None, "error": "Invalid command."}
        client.socket.sendall(b"x" * 200_000)
        await until(lambda: mailbox.holder is None)


@pytest.mark.anyio
async def test_a_holder_that_stops_reading_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(holder_link, "MAX_UNSENT", 10_000)
    async with listening(tmp_path) as (mailbox, attach):
        await attach()
        for _ in range(20_000):
            if mailbox.holder is None:
                break
            mailbox.cancel(mailbox.request("main", URL, "g" * 1000, {}).id, "")
            await asyncio.sleep(0)
        assert mailbox.holder is None


# One Holder, pings and reconnecting


@pytest.mark.anyio
async def test_a_second_holder_is_refused_while_the_first_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(holder_link, "PONG_SECONDS", 0.5)
    async with listening(tmp_path) as (mailbox, attach):
        first = await attach()
        holder = mailbox.holder
        answering = asyncio.create_task(asyncio.to_thread(first.event))
        with pytest.raises(Refused, match="Another Holder is attached"):
            await attach()
        assert mailbox.holder is holder
        job = post(mailbox)
        assert (await answering)["job_id"] == job.id
        await asyncio.to_thread(first.command, "claim", job_id=job.id, profile="agent")

        # Now the first says nothing, so the next one takes over and continues the job.
        second = await attach()
        assert mailbox.holder is not holder and second.jobs == [job.id]
        event = await asyncio.to_thread(second.event)
        assert (event["job_id"], event["state"], event["profile"]) == (job.id, "working", "agent")
        await until(lambda: job.open)
        reply = await asyncio.to_thread(
            lambda: second.command("finish", job_id=job.id, outcome="done", message="Signed in."))
        assert reply["ok"] and job.state == "done" and job.close_browser


@pytest.mark.anyio
async def test_a_silent_holder_is_dropped_by_the_regular_ping(tmp_path, monkeypatch):
    monkeypatch.setattr(holder_link, "PING_SECONDS", 0.05)
    monkeypatch.setattr(holder_link, "PONG_SECONDS", 0.2)
    async with listening(tmp_path) as (mailbox, attach):
        client = await attach()
        answering = asyncio.create_task(asyncio.to_thread(client.event))
        await asyncio.sleep(0.6)
        assert mailbox.holder is not None
        post(mailbox)
        await answering
        await until(lambda: mailbox.holder is None)


@pytest.mark.anyio
async def test_a_holder_that_reconnects_in_time_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox_module, "RECONNECT_SECONDS", 0.4)
    async with listening(tmp_path) as (mailbox, attach):
        first = await attach()
        job, ended = post(mailbox), post(mailbox, "other")
        await asyncio.to_thread(first.command, "claim", job_id=job.id, profile="temporary")
        question = (await asyncio.to_thread(
            lambda: first.command("ask", job_id=job.id, text="Which time?")))["question_id"]
        first.close()
        await until(lambda: mailbox.holder is None)
        assert job.state == "question" and not mailbox.agent_view(job)["holder_attached"]
        # The agent answers and the owner cancels while the Holder is away.
        mailbox.answer("main", job.id, question, "10:30")
        mailbox.cancel(ended.id, "Stop.")
        second = await attach()
        assert second.jobs == [job.id]
        event = await asyncio.to_thread(second.event)
        assert (event["state"], event["answer"]) == ("working", "10:30")
        await asyncio.sleep(0.6)
        assert job.state == "working"


@pytest.mark.anyio
async def test_a_holder_that_stays_away_fails_every_open_job(tmp_path, monkeypatch):
    assert mailbox_module.RECONNECT_SECONDS == 60
    monkeypatch.setattr(mailbox_module, "RECONNECT_SECONDS", 0.2)
    async with listening(tmp_path) as (mailbox, attach):
        client = await attach()
        job, waiting = post(mailbox), post(mailbox, "other")
        await asyncio.to_thread(client.command, "claim", job_id=job.id, profile="agent")
        client.close()
        await asyncio.wait_for(job.ended.wait(), 5)
        assert (job.state, job.message) == ("failed", "The Secret Holder disconnected.") and job.close_browser
        # Nobody touched the page of the job that was never claimed.
        assert waiting.state == "failed" and not waiting.close_browser
        assert (await attach()).jobs == []


@pytest.mark.anyio
async def test_stopping_the_server_fails_a_claimed_job(tmp_path):
    async with listening(tmp_path) as (mailbox, attach):
        client = await attach()
        job = post(mailbox)
        await asyncio.to_thread(client.command, "claim", job_id=job.id, profile="agent")
    assert job.state == "failed" and mailbox.holder is None


# The secret file


@pytest.mark.anyio
async def test_replacing_the_secret_works_without_a_restart_and_drops_the_holder(tmp_path, monkeypatch):
    monkeypatch.setattr(holder_link, "PING_SECONDS", 0.05)
    async with listening(tmp_path) as (mailbox, attach):
        old = load_secret(tmp_path)
        client = await attach()
        waiting = asyncio.create_task(asyncio.to_thread(client.event))
        new = create_secret(tmp_path)
        assert new != old and secret_path(tmp_path).stat().st_mode & 0o777 == 0o600
        with pytest.raises(Refused):
            await waiting
        with pytest.raises(Refused):
            await attach(old)
        assert (await attach(new)).jobs == []
        assert [path.name for path in tmp_path.iterdir()] == ["holder-secret"]


@pytest.mark.anyio
@pytest.mark.parametrize("content", [b"", b"short\n", b"\xff" * 50])
async def test_an_unusable_secret_file_lets_nobody_in(tmp_path, caplog, content):
    secret_path(tmp_path).write_bytes(content)
    async with holder_lifespan(Mailbox(), tmp_path) as address:
        with pytest.raises(Refused):
            await asyncio.to_thread(HolderClient, address[1], content.decode("latin-1").strip(), timeout=5)
    assert "Create a new secret" in caplog.text


@pytest.mark.anyio
async def test_no_secret_means_no_port_and_the_default_is_loopback(tmp_path, monkeypatch, capsys):
    async with holder_lifespan(Mailbox(), tmp_path) as address:
        assert address is None
    create_secret(tmp_path)
    monkeypatch.delenv("TOBBYINBOX_HOLDER_PORT")
    with launcher.listen(0) as taken:
        busy = taken.getsockname()[1]
        monkeypatch.setattr(holder_link, "PREFERRED_PORT", busy)
        async with holder_lifespan(Mailbox(), tmp_path) as address:
            assert address[0] == "127.0.0.1" and address[1] != busy
        output = capsys.readouterr().out
        assert f"connect to 127.0.0.1:{address[1]}." in output and "not encrypted" not in output
        monkeypatch.setenv("TOBBYINBOX_HOLDER_PORT", str(busy))
        with pytest.raises(OSError):
            async with holder_lifespan(Mailbox(), tmp_path):
                pass
    monkeypatch.setenv("TOBBYINBOX_HOLDER_PORT", "0")
    monkeypatch.setenv("TOBBYINBOX_HOLDER_HOST", "0.0.0.0")
    async with holder_lifespan(Mailbox(), tmp_path):
        assert "not encrypted" in capsys.readouterr().out


def test_command_prints_a_new_secret_and_reset_keeps_it(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(state))
    monkeypatch.setattr(launcher, "serve", lambda *_: pytest.fail("The command started the web server."))
    monkeypatch.setattr(sys, "argv", ["tobbyinbox", "--new-holder-secret"])
    launcher.main()
    first = capsys.readouterr()
    assert first.out.strip() == load_secret(state) and "restart" in first.err
    launcher.main()
    second = capsys.readouterr()
    assert second.out.strip() == load_secret(state) != first.out.strip() and "restart" not in second.err
    reset_personal_data()
    assert load_secret(state) == second.out.strip()


def test_holder_options_need_a_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOBBYINBOX_STATE_DIR", str(tmp_path))
    parser = argparse.ArgumentParser()
    launcher.add_server_arguments(parser)
    for options in (["--holder-port", "9000"], ["--holder-host", "0.0.0.0"]):
        with pytest.raises(SystemExit):
            launcher.serve(parser, parser.parse_args(options))
        assert "--new-holder-secret" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        launcher.serve(parser, parser.parse_args(["--port", "9000", "--holder-port", "9000"]))
    assert "distinct ports" in capsys.readouterr().err


# Separate processes


@pytest.mark.anyio
async def test_a_separate_process_takes_jobs(tmp_path):
    async with listening(tmp_path) as (mailbox, attach):
        early = abandoned(mailbox)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(SCRIPT), "--port", str(attach.port),
            "--secret-file", str(secret_path(tmp_path)), "--ask", "Which time?", "--choice", "10:30", "--jobs", "2",
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(20):
                for job in (early, None):
                    job = job or post(mailbox)
                    while job.state != "question":
                        await mailbox.wait("main", job.id, 1)
                    mailbox.answer("main", job.id, job.question.id, job.question.choices[0])
                    await job.ended.wait()
                    assert (job.state, job.message) == ("done", "Finished with 10:30.")
                output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    assert json.loads(output.splitlines()[0]) == {"attached": True, "jobs": [early.id]}
    assert load_secret(tmp_path).encode() not in output


@contextmanager
def server(state, *options):
    """The real server process. Yields it and its first lines of output, up to the sign-in address."""
    env = {**os.environ, "TOBBYINBOX_STATE_DIR": str(state), "TOBBYINBOX_ACCESS_TOKEN": "test-token"}
    env.pop("TOBBYINBOX_HOLDER_PORT")
    process = subprocess.Popen(
        [sys.executable, "-m", "tobbyinbox", "--scheduler", "external", *options],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    lines = []
    try:
        yield process, lines
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            lines.append(process.communicate(timeout=20)[0])
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise


def holder_port(process, lines):
    for line in process.stdout:
        lines.append(line)
        if match := re.search(r"A Secret Holder can connect to 127\.0\.0\.1:(\d+)\.", line):
            return int(match[1])
    pytest.fail("".join(lines))


def test_the_secret_survives_an_upgrade_and_a_restart(tmp_path):
    # State as the previous version left it: it had no secret, and other files must stay as they are.
    settings = tmp_path / "agent-backend.json"
    settings.write_text('{"agent":"claude"}')
    command = [sys.executable, "-m", "tobbyinbox", "--new-holder-secret"]
    env = {**os.environ, "TOBBYINBOX_STATE_DIR": str(tmp_path)}
    secret = subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout.strip()
    # The file format is fixed: one line of text that later versions must keep reading.
    assert secret_path(tmp_path).read_text() == secret + "\n"
    output = []
    for _ in range(2):
        with server(tmp_path) as (process, lines):
            client = HolderClient(holder_port(process, lines), secret, timeout=10)
            assert client.jobs == []
            client.close()
            with pytest.raises(Refused):
                HolderClient(int(re.search(r":(\d+)\.\n", lines[-1])[1]), "w" * 43, timeout=10)
        output += lines
        assert process.returncode in (0, -signal.SIGTERM), "".join(lines)
        assert secret_path(tmp_path).read_text() == secret + "\n"
    assert settings.read_text() == '{"agent":"claude"}'
    assert secret not in "".join(output) and "Traceback" not in "".join(output)
