"""Bounded workflow polls rotate durably and preserve execution capacity."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import automation_models as am
from app.services import resource_leases, workflow_engine as workflow


class WorkflowPollFairnessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        tables = [model.__table__ for model in (am.WorkflowRun, am.NodeRun, am.WorkflowOutbox, am.ResourceLease)]
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: am.Base.metadata.create_all(sync, tables=tables))
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.created = datetime(2025, 1, 1, tzinfo=timezone.utc)
        self.polled = []
        self.enterContext(patch.object(workflow, "_poll_node", side_effect=self.record_poll))
        self.schedule = self.enterContext(patch.object(workflow, "_schedule", new_callable=AsyncMock))
        self.watch = self.enterContext(patch.object(workflow, "_watch_stalled", AsyncMock(return_value=0)))

    async def record_poll(self, session, run, node):
        self.polled.append(run.id)

    def add(self, session, run_id, state, created=None):
        created = created or self.created
        session.add(am.WorkflowRun(id=run_id, task_id=run_id, plugin_id="fixture",
                                   plugin_version_id="version", state=state,
                                   created_at=created, updated_at=created))
        session.add(am.NodeRun(id="node-" + run_id, run_id=run_id, node_key="test",
                               node_type="human_review" if state == "waiting_human" else "ai",
                               state=state, idempotency_key=run_id))

    async def test_more_than_a_batch_of_old_approvals_preserves_machine_progress(self):
        async with self.sessions() as session:
            for index in reversed(range(105)):
                self.add(session, f"review-{index:03}", "waiting_human")
            self.add(session, "machine-new", "running", self.created + timedelta(days=1))
            await session.commit()
            first = await workflow.tick(session)

        self.assertEqual(first["polled"], 100)
        self.assertEqual(self.polled[0], "machine-new")
        self.assertEqual(self.polled[1:], [f"review-{index:03}" for index in range(99)])
        self.polled.clear()
        async with self.sessions() as session:
            second = await workflow.tick(session)
            updated_at = await session.scalar(select(am.WorkflowRun.updated_at).where(am.WorkflowRun.id == "machine-new"))
        self.assertEqual(second["polled"], 100)
        self.assertEqual(self.polled[:7], ["machine-new", *(f"review-{index:03}" for index in range(99, 105))])
        self.assertEqual(updated_at.replace(tzinfo=timezone.utc), self.created + timedelta(days=1))

    async def test_both_queues_rotate_and_share_unused_capacity(self):
        with patch.multiple(workflow, _RUN_POLL_BATCH=4, _HUMAN_POLL_RESERVE=1):
            async with self.sessions() as session:
                for index in range(4):
                    self.add(session, f"machine-{index}", "running")
                    self.add(session, f"review-{index}", "waiting_human")
                await session.commit()
                self.assertEqual((await workflow.tick(session))["polled"], 4)
            self.assertEqual(self.polled, ["machine-0", "machine-1", "machine-2", "review-0"])
            async with self.sessions() as session:
                self.assertEqual((await workflow.tick(session))["polled"], 4)
            self.assertEqual(self.polled[4], "machine-3")
            self.assertEqual(self.polled[7], "review-1")

    async def test_live_leases_do_not_take_all_candidate_slots(self):
        async with self.sessions() as other:
            self.add(other, "machine-locked", "running")
            self.add(other, "machine-next", "running")
            await other.commit()
            lease = await resource_leases.acquire(other, "workflow-run", "machine-locked", owner="other-hub")
            with patch.multiple(workflow, _RUN_POLL_BATCH=1, _HUMAN_POLL_RESERVE=1):
                async with self.sessions() as session:
                    result = await workflow.tick(session)
                self.assertEqual(result["polled"], 1)
                self.assertEqual(self.polled, ["machine-next"])
                await resource_leases.release(other, lease)
                async with self.sessions() as session:
                    await workflow.tick(session)
        self.assertEqual(self.polled[-1], "machine-locked")

    async def test_new_runs_do_not_starve_a_previously_polled_run(self):
        old_attempt = self.created + timedelta(days=1)
        with patch.multiple(workflow, _RUN_POLL_BATCH=1, _HUMAN_POLL_RESERVE=1):
            async with self.sessions() as session:
                self.add(session, "older-machine", "running")
                await session.commit()
                with patch.object(workflow, "_now", return_value=old_attempt):
                    self.assertEqual((await workflow.tick(session))["polled"], 1)
                for index in range(4):
                    now = old_attempt + timedelta(seconds=index + 1)
                    for suffix in ("a", "b"):
                        self.add(session, f"new-machine-{index}-{suffix}", "running", now)
                    await session.commit()
                    with patch.object(workflow, "_now", return_value=now):
                        self.assertEqual((await workflow.tick(session))["polled"], 1)
        self.assertEqual(self.polled[:2], ["older-machine", "older-machine"])

    async def test_second_hub_skips_a_stale_candidate_after_lease_release(self):
        async with self.sessions() as other:
            self.add(other, "machine", "running")
            await other.commit()
            snapshot = await workflow._poll_candidates(other, workflow._now())
            await other.commit()

            async with self.sessions() as first_hub:
                self.assertEqual((await workflow.tick(first_hub))["polled"], 1)

            with patch.object(workflow, "_poll_candidates", AsyncMock(return_value=snapshot)):
                result = await workflow.tick(other)
        self.assertEqual((result["polled"], result["contended"]), (0, 1))
        self.assertEqual(self.polled, ["machine"])

    async def test_poll_stamp_advances_when_the_clock_has_not_advanced(self):
        now = datetime(2025, 12, 2, 3, 4, 5, tzinfo=timezone.utc)
        async with self.sessions() as session:
            self.add(session, "machine", "running")
            await session.commit()
            with patch.object(workflow, "_now", return_value=now):
                for _ in range(3):
                    self.assertEqual((await workflow.tick(session))["polled"], 1)
            last = await session.scalar(select(am.WorkflowRun.last_polled_at))
        self.assertIsNotNone(last)
        self.assertEqual(last.replace(tzinfo=timezone.utc), now + timedelta(microseconds=2))

    async def test_failing_run_leaves_room_for_next_candidate(self):
        async with self.sessions() as session:
            self.add(session, "machine-fails", "running")
            self.add(session, "machine-works", "running")
            await session.commit()
            with patch.multiple(workflow, _RUN_POLL_BATCH=1, _HUMAN_POLL_RESERVE=1):
                with patch.object(workflow, "_poll_node", side_effect=RuntimeError("isolated poll error")):
                    with self.assertLogs("uvicorn.error", level="ERROR"):
                        self.assertEqual((await workflow.tick(session))["polled"], 0)
                self.assertEqual((await workflow.tick(session))["polled"], 1)
        self.assertEqual(self.polled, ["machine-works"])
