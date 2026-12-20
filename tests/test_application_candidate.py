"""Opt in with TABBRAID_CANDIDATE pointing to the installed CLI."""
import os
import unittest

from tobbyinbox.application_runtime import LIMITS, ApplicationRuntime, RuntimeFailure, Service

candidate = os.environ.get("TABBRAID_CANDIDATE")


@unittest.skipUnless(candidate, "requires installed TabBraid application runtime")
class CandidateTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch(self):
        from tobbyinbox.application_services import SDK

        runtime = ApplicationRuntime((candidate,))
        self.addAsyncCleanup(runtime.aclose)

        async def read(params):
            return params["path"]

        result = await runtime.run(
            SDK, "async (args, api) => api.library.read(args.path)", {"path": "report"},
            services={"library.read": Service(read)}, requested=["library.read"],
        )
        self.assertEqual(result, "report")
        self.assertEqual(runtime.limits, LIMITS)
        with self.assertRaisesRegex(RuntimeFailure, "limit_exceeded"):
            await runtime.run(SDK, "async n => 'x'.repeat(n)", LIMITS["summaryBytes"])
        self.assertEqual(await runtime.run(SDK, "async () => 42", {}), 42)
