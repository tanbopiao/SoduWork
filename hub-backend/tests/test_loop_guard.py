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

    async def test_note_failure_degrades_after_threshold(self):
        for i in range(loop_guard._TICK_FAILURE_THRESHOLD - 1):
            loop_guard.note_failure("plugin_workflow", f"ValueError: {i}")
        snap = loop_guard.snapshot()
        self.assertEqual(snap["loops"]["plugin_workflow"]["state"], "ok")
        self.assertEqual(snap["status"], "ok")
        loop_guard.note_failure("plugin_workflow", "ValueError: final")
        snap = loop_guard.snapshot()
        self.assertEqual(snap["loops"]["plugin_workflow"]["state"], "degraded")
        self.assertEqual(snap["status"], "degraded")
        self.assertEqual(
            snap["loops"]["plugin_workflow"]["consecutiveFailures"],
            loop_guard._TICK_FAILURE_THRESHOLD)
        self.assertIn("ValueError", snap["loops"]["plugin_workflow"]["lastTickError"])

    async def test_note_success_resets_failures(self):
        for i in range(loop_guard._TICK_FAILURE_THRESHOLD):
            loop_guard.note_failure("plugin_workflow", f"ValueError: {i}")
        self.assertEqual(loop_guard.snapshot()["status"], "degraded")
        loop_guard.note_success("plugin_workflow")
        snap = loop_guard.snapshot()
        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["loops"]["plugin_workflow"]["consecutiveFailures"], 0)

    async def test_note_failure_creates_entry_without_spawn(self):
        # Cluster mode never spawns the guard, but reported failures must still be visible.
        loop_guard.note_failure("solo_loop", "KeyError: x")
        snap = loop_guard.snapshot()
        self.assertIn("solo_loop", snap["loops"])
        self.assertEqual(snap["loops"]["solo_loop"]["consecutiveFailures"], 1)

    async def test_restart_escalation_alert_logged(self):
        with mock.patch.object(loop_guard, "log") as guarded_log:
            async def always_fails():
                raise ValueError("down")

            loop_guard.spawn(always_fails, "escalate")
            await asyncio.sleep(0.4)
            escalation = [call for call in guarded_log.error.call_args_list
                          if "告警预算" in str(call.args)]
            self.assertTrue(escalation, "expected an escalation alert at the restart budget")


if __name__ == "__main__":
    unittest.main()
