"""Single-event-loop application runtime. Call aclose() at shutdown."""
import asyncio
import json
import math
import secrets
import socket
from dataclasses import dataclass
from typing import Awaitable, Callable

LIMITS = dict(
    frameBytes=4194304,
    summaryBytes=16384,
    timeoutMs=60000,
    heapBytes=134217728,
    queueBytes=8388608,
    maxPending=16,
    maxCalls=1024,
    maxDepth=64,
)


class RuntimeFailure(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason
        self.unknown_writes = set()
        self.acknowledged = []


@dataclass(frozen=True)
class Service:
    """Trusted, cancellation-safe handler bound to caller and resource policy."""

    invoke: Callable[[dict], Awaitable[object]]
    destination: str | None = None  # Required for writes
    is_write: Callable[[dict], bool] | None = None


def _check(value, depth):
    if type(value) in (list, dict):
        if depth <= 0:
            raise ValueError
        if isinstance(value, dict):
            if any(type(k) is not str for k in value):
                raise ValueError
            value = value.values()
        for item in value:
            _check(item, depth - 1)
    elif type(value) is int:
        if abs(value) >= 2**53:
            raise ValueError
    elif type(value) is float:
        if not math.isfinite(value) or (value.is_integer() and abs(value) >= 2**53):
            raise ValueError
    elif type(value) not in (str, bool, type(None)):
        raise ValueError


def _encode(value, depth):
    _check(value, depth)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _request(number, method, params):
    return dict(jsonrpc="2.0", id=f"host-{number}", method=method, params=params)


def _reply(msg):
    if set(msg) == {"jsonrpc", "id", "result"}:
        return msg["result"]
    err = msg.get("error")
    if (
        set(msg) != {"jsonrpc", "id", "error"}
        or not isinstance(err, dict)
        or type(err.get("code")) is not int
        or not isinstance(err.get("message"), str)
    ):
        raise ValueError
    data = err.get("data")
    reason = data.get("reason") if isinstance(data, dict) else None
    if reason not in (
        "busy",
        "cancelled",
        "timeout",
        "pending_calls",
        "limit_exceeded",
        "denied",
        "script_error",
    ):
        reason = "runtime_error"
    raise RuntimeFailure(reason)


class ApplicationRuntime:
    def __init__(self, command=("tabbraid",), queue_size=16):
        self.command = tuple(command)
        self.capacity = queue_size + 1
        self.admitted = 0
        self.slot = asyncio.Lock()
        self.process = None
        self.closed = False

    async def _retire(self):
        if self.process:
            self.sock.close()
            if self.process.returncode is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
            await self.process.wait()
            self.process = None

    async def aclose(self):
        self.closed = True
        async with self.slot:
            await self._retire()

    async def _start(self):
        self.limits = LIMITS.copy()
        self.serial = 1
        self.last_js = self.queued = 0
        self.writer = asyncio.Lock()
        self.sock, child = socket.socketpair(socket.AF_UNIX)
        try:
            self.sock.setblocking(False)
            with child:
                fd = child.fileno()
                if fd <= 2:
                    raise ValueError
                self.process = await asyncio.create_subprocess_exec(
                    *self.command,
                    "--application-runtime",
                    "--host-rpc-fd",
                    str(fd),
                    pass_fds=(fd,),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
        except BaseException:
            self.sock.close()
            raise
        async with asyncio.timeout(10):
            await self._send(
                _request(1, "runtime.hello", dict(version=1, limits=LIMITS))
            )
            msg = await self._receive()
            if msg["id"] != "host-1":
                raise ValueError
            result = _reply(msg)
            limits = result["limits"]
            if (
                type(result["version"]) is not int
                or result["version"] != 1
                or limits.keys() != LIMITS.keys()
                or any(
                    type(v) is not int or not 0 < v <= LIMITS[k]
                    for k, v in limits.items()
                )
            ):
                raise ValueError
            self.limits = limits

    async def _read(self, size):
        buf = bytearray()
        while len(buf) < size:
            chunk = await asyncio.get_running_loop().sock_recv(
                self.sock, size - len(buf)
            )
            if not chunk:
                raise ConnectionError
            buf.extend(chunk)
        return buf

    async def _receive(self):
        size = int.from_bytes(await self._read(4), "big")
        if not 0 < size <= min(self.limits["frameBytes"], self.limits["queueBytes"]):
            raise ValueError
        msg = json.loads((await self._read(size)).decode(), object_pairs_hook=_unique)
        _encode(msg, self.limits["maxDepth"])
        if (
            not isinstance(msg, dict)
            or msg.get("jsonrpc") != "2.0"
            or type(msg.get("id")) is not str
        ):
            raise ValueError
        return msg

    async def _send(self, msg):
        payload = _encode(msg, self.limits["maxDepth"])
        size = len(payload)
        reserve = 128 if msg.get("method") != "runtime.cancel" else 0
        if (
            size > self.limits["frameBytes"]
            or self.queued + size + reserve > self.limits["queueBytes"]
        ):
            raise RuntimeFailure("limit_exceeded")
        self.queued += size
        try:
            async with self.writer:
                await asyncio.get_running_loop().sock_sendall(
                    self.sock, size.to_bytes(4, "big") + payload
                )
        finally:
            self.queued -= size

    async def run(
        self, sdk, source, args, *, services=None, requested=(), timeout_ms=60000
    ):
        """Intersect script requests with caller-authorized services. Cancel via Task.cancel()."""
        if self.admitted >= self.capacity:
            raise RuntimeFailure("busy")
        if (
            type(timeout_ms) is not int
            or timeout_ms <= 0
            or not isinstance(sdk, str)
            or not isinstance(source, str)
        ):
            raise RuntimeFailure("invalid_request")
        try:
            _encode(args, LIMITS["maxDepth"] - 2)
        except (ValueError, RecursionError):
            raise RuntimeFailure("invalid_request") from None
        requested = set(requested)
        grants = {k: v for k, v in (services or {}).items() if k in requested}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(timeout_ms, LIMITS["timeoutMs"]) / 1000
        self.admitted += 1
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    await self.slot.acquire()
            except TimeoutError:
                raise RuntimeFailure("timeout") from None
            try:
                if self.closed:
                    raise RuntimeFailure("unavailable")
                if not self.process:
                    try:
                        async with asyncio.timeout_at(deadline):
                            await self._start()
                    except BaseException as exc:
                        await self._retire()
                        if isinstance(exc, Exception):
                            raise RuntimeFailure("unavailable") from None
                        raise
                ms = min(int((deadline - loop.time()) * 1000), self.limits["timeoutMs"])
                if ms <= 0:
                    raise RuntimeFailure("timeout")
                self.serial += 1
                params = dict(
                    execution=secrets.token_hex(16),
                    sdk=sdk,
                    source=source,
                    args=args,
                    timeoutMs=ms,
                )
                return await _Run(self, grants, params).execute()
            finally:
                self.slot.release()
        finally:
            self.admitted -= 1


class _Run:
    def __init__(self, runtime, grants, params):
        self.runtime = runtime
        self.grants = grants
        self.params = params
        self.active = True
        self.tasks = set()
        self.locks = {}
        self.started = set()
        self.acknowledged = []
        self.calls = 0

    async def execute(self):
        exchange = asyncio.create_task(self._exchange())
        try:
            async with asyncio.timeout(self.params["timeoutMs"] / 1000):
                return await asyncio.shield(exchange)
        except BaseException as exc:
            self.active = False
            cleanup = asyncio.create_task(self._cleanup(exchange, exc))
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError as cancelled:
                    exc = cancelled
            cleanup.result()
            if isinstance(exc, asyncio.CancelledError):
                failure = exc
            elif isinstance(exc, RuntimeFailure):
                failure = exc
            else:
                failure = RuntimeFailure(
                    "timeout" if isinstance(exc, TimeoutError) else "disconnected"
                )
            failure.unknown_writes = self.started.copy()
            failure.acknowledged = self.acknowledged.copy()
            raise failure from None

    async def _cleanup(self, exchange, exc):
        rt = self.runtime
        for task in self.tasks:
            task.cancel()
        if (
            isinstance(exc, (TimeoutError, asyncio.CancelledError))
            and not exchange.done()
        ):
            rt.serial += 1
            try:
                async with asyncio.timeout(1):
                    await rt._send(
                        _request(
                            rt.serial,
                            "runtime.cancel",
                            dict(execution=self.params["execution"]),
                        )
                    )
                    await asyncio.gather(
                        asyncio.shield(exchange), return_exceptions=True
                    )
            except Exception:
                pass
        exchange.cancel()
        await rt._retire()
        await asyncio.gather(exchange, *self.tasks, return_exceptions=True)

    async def _exchange(self):
        rt = self.runtime
        request = _request(rt.serial, "runtime.run", self.params)
        await rt._send(request)
        terminal = acknowledged = False
        while True:
            msg = await rt._receive()
            key = msg["id"]
            if "method" in msg:
                await self._dispatch(msg)
            elif key == request["id"]:
                terminal = True
                pending = bool(self.tasks)
                self.active = False
                if self.tasks:
                    await asyncio.gather(*self.tasks, return_exceptions=True)
                if self.started and key == f"host-{rt.serial}":
                    raise RuntimeFailure("outcome_unknown")
                if pending:
                    raise RuntimeFailure("pending_calls")
                if key == f"host-{rt.serial}":
                    result = _reply(msg)
                    if (
                        len(_encode(result, rt.limits["maxDepth"]))
                        > rt.limits["summaryBytes"]
                    ):
                        raise RuntimeFailure("limit_exceeded")
                    return result
            elif key == f"host-{rt.serial}":
                ack = _reply(msg)
                if type(ack["accepted"]) is not bool:
                    raise ValueError
                acknowledged = True
            elif (
                not key.startswith("host-")
                or not 0 < int(key[5:]) < rt.serial
                or key != f"host-{int(key[5:])}"
            ):
                raise ValueError
            if terminal and acknowledged:
                return

    async def _error(self, key, reason, code=-32000):
        await self.runtime._send(
            dict(
                jsonrpc="2.0",
                id=key,
                error=dict(code=code, message=reason, data=dict(reason=reason)),
            )
        )

    async def _dispatch(self, msg):
        rt = self.runtime
        key = msg["id"]
        if not key.startswith("js-") or not key[3:].isascii() or not key[3:].isdigit():
            raise ValueError
        number = int(key[3:])
        if number <= rt.last_js or key != f"js-{number}":
            raise ValueError
        rt.last_js = number
        self.calls += 1
        if self.calls > rt.limits["maxCalls"]:
            raise RuntimeFailure("limit_exceeded")
        if "result" in msg or "error" in msg or type(msg["method"]) is not str:
            return await self._error(key, "invalid_request", -32600)
        if msg["method"] != "host.call":
            return await self._error(key, "method_not_found", -32601)
        p = msg.get("params")
        if (
            not isinstance(p, dict)
            or set(p) != {"method", "execution", "params"}
            or type(p["method"]) is not str
            or not isinstance(p["params"], dict)
        ):
            return await self._error(key, "invalid_params", -32602)
        service = self.grants.get(p["method"])
        if not self.active or p["execution"] != self.params["execution"] or not service:
            return await self._error(key, "denied")
        if len(self.tasks) >= rt.limits["maxPending"]:
            return await self._error(key, "limit_exceeded")
        task = asyncio.create_task(self._callback(key, service, p["params"]))
        self.tasks.add(task)

    async def _callback(self, key, service, params):
        dest = service.destination
        try:
            try:
                lock = (
                    asyncio.Lock()
                    if dest is None
                    else self.locks.setdefault(dest, asyncio.Lock())
                )
                async with lock:
                    if not self.active:
                        return
                    writing = dest is not None and (
                        service.is_write is None or service.is_write(params)
                    )
                    if writing:
                        self.started.add(key)
                    result = await service.invoke(params)
                    if writing:
                        self.started.remove(key)
                        self.acknowledged.append(key)
            except PermissionError:
                self.started.discard(key)
                await self._error(key, "denied")
            except Exception:
                await self._error(key, "service_error")
            else:
                await self.runtime._send(dict(jsonrpc="2.0", id=key, result=result))
        except Exception:
            # Wake the reader even if the peer is waiting for this response.
            self.runtime.sock.shutdown(socket.SHUT_RDWR)
        finally:
            self.tasks.discard(asyncio.current_task())
