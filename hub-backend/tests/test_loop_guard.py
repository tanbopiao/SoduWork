"""Background-loop guard: self-healing restarts and health grading.

Cluster mode already restarts failed loops (cluster_control.supervise); single-process
deployments used to log a dead loop and wait for a human. The guard restarts failed
loops with capped backoff and reports per-loop liveness on /healthz.
"""
import asyncio
import time
import unittest
from unittest import mock

from app.services import loop_guard


class LoopGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        loop_guard._loops.clear()
        self.backoff = mock.patch.object(loop_guard, "_RESTART_BACKOFF_SECONDS", 0.01)
        self.backoff.start()

    def tearDown(self):
        self.backoff.stop()
        loop_guard._loops.clear()

    async def test_failed_loop_restarts_and_recovers(self):
        attempts = {"n": 0}

        async def flaky():
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise RuntimeError("boom")
            await asyncio.sleep(3600)

        task = loop_guard.spawn(flaky, "flaky")
        await asyncio.sleep(0.1)
        self.assertFalse(task.done() and task.exception())
        self.assertEqual(attempts["n"], 2)
        snap = loop_guard.snapshot()
        self.assertEqual(snap["loops"]["flaky"]["restarts"], 1)
        self.assertEqual(snap["loops"]["flaky"]["state"], "degraded")
        self.assertEqual(snap["status"], "degraded")

    async def test_clean_exit_is_not_restarted(self):
        async def disabled():
            return None

        loop_guard.spawn(disabled, "disabled")
        await asyncio.sleep(0.05)
        snap = loop_guard.snapshot()
        self.assertEqual(snap["loops"]["disabled"]["state"], "stopped")
        self.assertEqual(snap["loops"]["disabled"]["restarts"], 0)

    async def test_restarting_loop_grades_failing(self):
        async def always_fails():
            raise ValueError("down")

        loop_guard.spawn(always_fails, "down")
        await asyncio.sleep(0.05)
        snap = loop_guard.snapshot()
        self.assertEqual(snap["loops"]["down"]["state"], "restarting")
        self.assertEqual(snap["status"], "failing")
        self.assertIn("ValueError", snap["loops"]["down"]["lastError"])

    async def test_healthy_loop_grades_ok(self):
        async def steady():
            await asyncio.sleep(3600)

        loop_guard.spawn(steady, "steady")
        await asyncio.sleep(0.05)
        snap = loop_guard.snapshot()
        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["loops"]["steady"]["state"], "ok")
        self.assertEqual(snap["loops"]["steady"]["restarts"], 0)

    async def test_degraded_window_expires_back_to_ok(self):
        async def steady():
            await asyncio.sleep(3600)

        loop_guard.spawn(steady, "steady")
        await asyncio.sleep(0.05)
        # Simulate an old failure outside the degraded window.
        loop_guard._loops["steady"]["lastErrorAt"] = time.time() - 3600
        self.assertEqual(loop_guard.snapshot()["status"], "ok")


if __name__ == "__main__":
    unittest.main()
