"""Run the chat router and viewer relay as channels on the workspace WebSocket."""

import asyncio
import json
from dataclasses import dataclass
from typing import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

PROTOCOL = "tobbyinbox.workspace.v1"


@dataclass
class Channel:
    id: int
    inbox: asyncio.Queue[Message]
    task: asyncio.Task[None]


async def workspace_socket(
    scope: Scope, receive: Receive, send: Send, chat: ASGIApp,
    viewer: Callable[[str], ASGIApp | None],
) -> None:
    if (await receive())["type"] != "websocket.connect":
        return
    await send({"type": "websocket.accept", "subprotocol": PROTOCOL})
    channels: dict[str, Channel] = {}
    retiring: set[asyncio.Task[None]] = set()
    send_lock = asyncio.Lock()

    async def emit(name: str, number: int, event: str, **fields) -> None:
        async with send_lock:
            await send({"type": "websocket.send", "text": json.dumps(
                {"channel": name, "id": number, "event": event, **fields},
            )})

    async def run(name: str, number: int, app: ASGIApp, inbox: asyncio.Queue[Message]) -> None:
        async def send_channel(message: Message) -> None:
            if message["type"] == "websocket.accept":
                await emit(name, number, "open")
            elif message["type"] == "websocket.send" and "text" in message:
                await emit(name, number, "message", data=message["text"])

        try:
            await app(scope, inbox.get, send_channel)
        finally:
            # The transport owner reports disconnects to the channel handlers.
            # A local upstream failure closes only that logical channel.
            if not asyncio.current_task().cancelling():
                await emit(name, number, "close")

    def finished(task: asyncio.Task[None]) -> None:
        retiring.discard(task)
        if not task.cancelled():
            task.result()

    def dispose(name: str) -> None:
        channel = channels.pop(name, None)
        if channel:
            # A viewer's upstream shutdown must not block commands to chat.
            retiring.add(channel.task)
            channel.task.add_done_callback(finished)
            channel.task.cancel()

    try:
        while (packet := await receive())["type"] != "websocket.disconnect":
            data = packet.get("text")
            try:
                frame = json.loads(data or "")
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            if frame.get("event") == "ping":
                async with send_lock:
                    await send({"type": "websocket.send", "text": '{"event":"pong"}'})
                continue
            name, number, event = (frame.get(key) for key in ("channel", "id", "event"))
            if name not in ("chat", "viewer") or type(number) is not int:
                continue
            channel = channels.get(name)
            if event == "open":
                dispose(name)
                token = frame.get("token")
                target = chat if name == "chat" else viewer(token) if isinstance(token, str) else None
                if target is None:
                    await emit(name, number, "close")
                    continue
                inbox: asyncio.Queue[Message] = asyncio.Queue(maxsize=32)
                inbox.put_nowait({"type": "websocket.connect"})
                channels[name] = Channel(number, inbox, asyncio.create_task(run(name, number, target, inbox)))
            elif channel and channel.id == number:
                if event == "close":
                    dispose(name)
                elif event == "message" and isinstance(frame.get("data"), str) and not channel.task.done():
                    if channel.inbox.full():
                        dispose(name)
                        await emit(name, number, "close")
                    else:
                        channel.inbox.put_nowait({"type": "websocket.receive", "text": frame["data"]})
    finally:
        for name in list(channels):
            dispose(name)
        await asyncio.gather(*retiring, return_exceptions=True)
