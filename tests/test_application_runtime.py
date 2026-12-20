import asyncio
import sys
import unittest
from pathlib import Path

from tobbyinbox.application_runtime import ApplicationRuntime, RuntimeFailure, Service


class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    def runtime(self, mode="normal", **kwargs):
        command = (
            sys.executable,
            str(Path(__file__).with_name("fake_application_runtime.py")),
            mode,
        )
        rt = ApplicationRuntime(command, **kwargs)
        self.addAsyncCleanup(rt.aclose)
        return rt

    async def test_callbacks(self):
        rt = self.runtime()
        reads, writes = [], []
        ready = asyncio.Event()

        async def read(p):
            reads.append(p["index"])
            if len(reads) == 1:
                await ready.wait()
            else:
                ready.set()
            return "é"

        async def write(p):
            writes.append("start")
            await asyncio.sleep(0.01)
            writes.append("end")
            return p["index"]

        services = dict(
            read=Service(read), secret=Service(read), write=Service(write, "db")
        )
        self.assertEqual(
            await rt.run(
                "",
                "",
                "parallel",
                services=services,
                requested=["read", "write", "other"],
                timeout_ms=2000,
            ),
            "parallel",
        )
        self.assertEqual(reads, [1, 2])
        self.assertEqual(writes, ["start", "end"] * 2)
        process = rt.process
        self.assertEqual(await rt.run("", "", "late"), "late")
        self.assertIs(process, rt.process)

    async def test_hello(self):
        rt = self.runtime("version")
        with self.assertRaisesRegex(RuntimeFailure, "unavailable"):
            await rt.run("", "", {})
        self.assertIsNone(rt.process)

    async def test_frames_and_recovery(self):
        rt = self.runtime()
        for arg, reason in [
            ("bad", "disconnected"),
            ("invalid", "disconnected"),
            ("é" * 65, "limit_exceeded"),
        ]:
            with self.assertRaisesRegex(RuntimeFailure, reason):
                await rt.run("", "", arg, timeout_ms=2000)
            self.assertIsNone(rt.process)
            self.assertEqual(await rt.run("", "", "ok"), "ok")

    async def test_writes(self):
        rt = self.runtime()
        calls = []

        async def write(p):
            calls.append(p)
            await asyncio.sleep(0.1 if action == "pending" else 2)

        for action, reason in [
            ("drop", "disconnected"),
            ("cancel", "timeout"),
            ("pending", "pending_calls"),
        ]:
            with self.assertRaisesRegex(RuntimeFailure, reason) as error:
                await rt.run(
                    "",
                    "",
                    action,
                    requested=["write"],
                    services=dict(write=Service(write, "db")),
                    timeout_ms=500,
                )
            if action in ("drop", "cancel"):
                self.assertEqual(error.exception.unknown_writes, {"js-1"})
            self.assertEqual(await rt.run("", "", "ok"), "ok")
        self.assertEqual(len(calls), 3)

    async def test_queue_and_watchdog(self):
        rt = self.runtime(queue_size=1)
        await rt.run("", "", "ok")
        process = rt.process
        job = asyncio.create_task(rt.run("", "", "hang", timeout_ms=100))
        await asyncio.sleep(0.01)
        queued = asyncio.create_task(rt.run("", "", "later", timeout_ms=30))
        await asyncio.sleep(0)
        with self.assertRaisesRegex(RuntimeFailure, "busy"):
            await rt.run("", "", {})
        with self.assertRaisesRegex(RuntimeFailure, "timeout"):
            await queued
        with self.assertRaisesRegex(RuntimeFailure, "timeout"):
            await job
        self.assertIsNotNone(process.returncode)

    async def test_cancel(self):
        rt = self.runtime()
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def write(p):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        task = asyncio.create_task(
            rt.run(
                "",
                "",
                "cancel",
                requested=["write"],
                services=dict(write=Service(write, "db")),
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        process = rt.process
        task.cancel()
        try:
            await task
        except asyncio.CancelledError as exc:
            self.assertEqual(exc.unknown_writes, {"js-1"})
        else:
            self.fail("cancellation lost")
        self.assertTrue(stopped.is_set())
        self.assertIsNotNone(process.returncode)

    async def test_invalid_arguments(self):
        rt = self.runtime()
        for value in [float("nan"), float("inf"), 2**53, {"nested": object()}, (1,)]:
            with self.assertRaisesRegex(RuntimeFailure, "invalid_request"):
                await rt.run("", "", value)
        self.assertIsNone(rt.process)
