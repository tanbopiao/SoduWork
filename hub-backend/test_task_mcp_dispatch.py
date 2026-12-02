import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import automation_models as automation, models
from app.api import plugin_client_runs, task_mcp, tasks
from app.db import Base, get_session
from app.services import ai_exec, device_auth, task_dispatch, task_events, workflow_engine


class TaskMcpDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = object()
        self.client = SimpleNamespace(id="fixture-device")
        self.create = self.enterContext(
            patch.object(task_mcp.svc, "create_task", AsyncMock(return_value={"id": "fixture-task"})),
        )
        self.start = self.enterContext(patch.object(plugin_client_runs, "client_start_run", AsyncMock()))
        self.dispatch = self.enterContext(patch.object(tasks, "ai_dispatch_task", AsyncMock()))

    async def create_assigned(self, **options):
        return await task_mcp._call_tool(
            "task_create",
            {"title": "Fixture requirement", "assigneeKind": "ai", **options},
            self.session,
            self.client,
        )

    async def test_creates_task_once_and_starts_selected_workflow(self):
        result = await self.create_assigned(
            flow="fixture-binding", repoId="fixture-repo", agentId="fixture-agent", note="Fixture notes",
        )
        self.create.assert_awaited_once()
        self.assertEqual(self.create.await_args.kwargs, {"origin": "local"})
        self.start.assert_awaited_once_with(
            task_id="fixture-task",
            body={
                "bindingId": "fixture-binding", "instruction": "Fixture notes", "repoId": "fixture-repo",
                "execution": {"agentId": "fixture-agent"},
            },
            client=self.client,
            session=self.session,
        )
        self.dispatch.assert_not_awaited()
        self.assertEqual(result["id"], "fixture-task")
        self.assertTrue(result["flowStarted"])
        self.assertFalse(result["dispatched"])
        self.assertEqual(result["warn"], "")

    async def test_refused_workflow_keeps_created_task_and_reports_warning(self):
        self.start.side_effect = HTTPException(409, "Fixture binding unavailable")
        result = await self.create_assigned(flow="missing-binding")
        self.create.assert_awaited_once()
        self.start.assert_awaited_once()
        self.dispatch.assert_not_awaited()
        self.assertEqual(result["id"], "fixture-task")
        self.assertFalse(result["flowStarted"])
        self.assertFalse(result["dispatched"])
        self.assertIn("Fixture binding unavailable", result["warn"])

    async def test_no_workflow_uses_direct_dispatch(self):
        result = await self.create_assigned(agentId="fixture-agent")
        self.create.assert_awaited_once()
        self.start.assert_not_awaited()
        self.dispatch.assert_awaited_once_with(
            tid="fixture-task",
            body={
                "brief": "Fixture requirement", "assigneeId": "fixture-agent", "assigneeType": "agent",
            },
            client=self.client,
            session=self.session,
        )
        self.assertTrue(result["dispatched"])
        self.assertFalse(result["flowStarted"])
        self.assertEqual(result["warn"], "")


class TaskMcpWorkflowCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_visible_binding_can_be_selected_and_persisted_once(self):
        # Import the application so every table used by real task creation is registered.
        import app.main  # noqa: F401

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            session.add_all([
                models.OrgUnit(id="fixture-company", name="Fixture company"),
                models.OrgUnit(id="fixture-other-company", name="Fixture other company"),
                models.User(id="fixture-user", username="fixture-user", org_id="fixture-company", is_active=True),
                models.Client(id="fixture-device", user_ref="fixture-user", auth_state="active"),
            ])
            for suffix, org_id in (("visible", "fixture-company"), ("hidden", "fixture-other-company")):
                plugin_id, version_id = f"fixture-plugin-{suffix}", f"fixture-version-{suffix}"
                session.add_all([
                    automation.Plugin(
                        id=plugin_id, key=f"fixture-key-{suffix}", name=f"Fixture {suffix}",
                        org_id=org_id, enabled=True,
                    ),
                    automation.PluginVersion(
                        id=version_id, plugin_id=plugin_id, version="1.0.0", checksum=f"fixture-{suffix}",
                        workflow={"nodes": [{"key": "check", "type": "condition",
                                             "config": {"inputKey": "optional", "equals": False}}]},
                        trust_state="approved", enabled=True,
                    ),
                    automation.PluginBinding(
                        id=f"fixture-binding-{suffix}", org_id=org_id, plugin_id=plugin_id,
                        version_id=version_id, enabled=True,
                    ),
                ])
            await session.commit()
            client = await session.get(models.Client, "fixture-device")

            with patch.object(tasks, "list_ai_agents", AsyncMock(return_value={"agents": []})):
                options = await task_mcp._call_tool("task_options", {}, session, client)
            self.assertEqual([row["key"] for row in options["flows"]], ["fixture-binding-visible"])
            parser_choices = await task_mcp.svc._flow_choices(session, client)
            self.assertEqual([row["key"] for row in parser_choices], ["fixture-key-visible"])

            result = await task_mcp._call_tool(
                "task_create",
                {"title": "Fixture workflow request", "assigneeKind": "ai", "flow": options["flows"][0]["key"]},
                session, client,
            )
            self.assertTrue(result["flowStarted"], result["warn"])
            self.assertEqual(result["warn"], "")
            self.assertEqual(list(await session.scalars(select(models.Task.id))), [result["id"]])
            runs = list(await session.scalars(select(automation.WorkflowRun)))
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0].task_id, result["id"])
            self.assertEqual(runs[0].binding_id, "fixture-binding-visible")


class TaskMcpReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import app.main  # noqa: F401 - Register all real task creation tables.

        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="soduwork-mcp-receipts-"))
        database = (Path(directory) / "fixture.db").as_posix()
        engine = create_async_engine("sqlite+aiosqlite:///" + database)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.exec_driver_sql("BEGIN")
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions() as session:
            session.add_all([
                models.OrgUnit(id="company", name="Fixture company"),
                models.User(id="owner", username="fixture-owner", org_id="company", is_active=True),
                models.User(id="other", username="fixture-other", is_active=True),
                models.Client(id="device", user_ref="owner", auth_state="active"),
                models.Client(id="second-device", user_ref="owner", auth_state="active"),
                models.Client(id="other-device", user_ref="other", auth_state="active"),
                automation.Plugin(id="plugin", key="fixture-flow", name="Fixture flow",
                                  org_id="company", enabled=True),
                automation.PluginVersion(
                    id="version", plugin_id="plugin", version="1.0.0", checksum="fixture-checksum",
                    workflow={"nodes": [{"key": "check", "type": "condition",
                                         "config": {"inputKey": "optional", "equals": False}}]},
                    trust_state="approved", enabled=True),
                automation.PluginBinding(id="binding", org_id="company", plugin_id="plugin",
                                         version_id="version", enabled=True),
            ])
            await session.commit()

    async def call(self, args, client_id="device"):
        async with self.sessions() as session:
            client = await session.get(models.Client, client_id)
            return await task_mcp._call_tool("task_create", args, session, client)

    async def counts(self):
        async with self.sessions() as session:
            return [await session.scalar(select(func.count()).select_from(model)) for model in (
                models.Task, models.McpTaskCreateReceipt, automation.WorkflowRun,
                models.TaskNotificationOutbox,
            )]

    async def test_key_replay_preserves_one_task_and_notification(self):
        args = {"title": "Fixture requirement", "note": "Fixture context", "idempotencyKey": "once"}
        created = await self.call(args)
        replayed = await self.call(dict(reversed(tuple(args.items()))))
        self.assertEqual(replayed, created)
        self.assertEqual(await self.counts(), [1, 1, 0, 1])
        with self.assertRaisesRegex(ValueError, "idempotencyKey"):
            await self.call({**args, "title": "Changed intent"})
        with self.assertRaisesRegex(ValueError, "idempotencyKey"):
            await self.call({**args, "idempotencyKey": True})
        different = await self.call({**args, "idempotencyKey": "another-operation"})
        self.assertNotEqual(different["id"], created["id"])
        self.assertEqual(await self.counts(), [2, 2, 0, 2])

    async def test_scope_and_deleted_task_do_not_reuse_or_replace_a_receipt(self):
        args = {"title": "Fixture requirement", "idempotencyKey": "may-repeat"}
        first = await self.call(args)
        second = await self.call(args, "second-device")
        other = await self.call(args, "other-device")
        self.assertEqual(len({first["id"], second["id"], other["id"]}), 3)
        async with self.sessions() as session:
            await session.delete(await session.get(models.Task, first["id"]))
            await session.commit()
        with self.assertRaisesRegex(ValueError, "不存在"):
            await self.call(args)
        self.assertEqual((await self.counts())[:2], [2, 3])
        async with self.sessions() as session:
            device = await session.get(models.Client, "device")
            device.user_ref = "other"
            await session.commit()
        rebound = await self.call(args)
        self.assertNotIn(rebound["id"], {first["id"], second["id"], other["id"]})

    async def test_creation_failure_rolls_back_reserved_key(self):
        args = {"title": "Fixture requirement", "idempotencyKey": "rollback"}
        with patch.object(task_mcp.svc, "create_task", side_effect=RuntimeError("interrupted create")):
            with self.assertRaisesRegex(RuntimeError, "interrupted create"):
                await self.call(args)
        self.assertEqual(await self.counts(), [0, 0, 0, 0])
        self.assertTrue((await self.call(args))["id"])
        self.assertEqual(await self.counts(), [1, 1, 0, 1])

    async def test_workflow_retry_after_committed_run_with_lost_response(self):
        args = {"title": "Fixture workflow", "idempotencyKey": "workflow", "assigneeKind": "ai",
                "flow": "binding"}
        schedule = workflow_engine._schedule
        with patch.object(workflow_engine, "_schedule", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.call(args)
        self.assertEqual(await self.counts(), [1, 1, 1, 1])
        async with self.sessions() as session:
            run = await session.scalar(select(automation.WorkflowRun))
            run.state = "succeeded"
            run_id = run.id
            await session.commit()
        with patch.object(workflow_engine, "_schedule", wraps=schedule) as resumed:
            out = await self.call(args)
            resumed.assert_not_awaited()
        self.assertTrue(out["flowStarted"], out["warn"])
        self.assertEqual(out, await self.call(args))
        self.assertEqual(await self.counts(), [1, 1, 1, 1])
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(automation.WorkflowRun.id)), run_id)

    async def test_concurrent_key_claim_starts_direct_dispatch_once(self):
        args = {"title": "Fixture direct", "idempotencyKey": "concurrent", "assigneeKind": "ai"}
        started, release = asyncio.Event(), asyncio.Event()

        async def launch(*args, **kwargs):
            started.set()
            await release.wait()
            return {"ok": True}

        with patch.object(task_dispatch, "dispatch", side_effect=launch) as dispatch:
            first = asyncio.create_task(self.call(args))
            try:
                await asyncio.wait_for(started.wait(), 10)
                pending = await asyncio.wait_for(self.call(args), 10)
                self.assertTrue(pending["pending"])
                self.assertFalse(pending["dispatched"])
            finally:
                release.set()
                original = await first
            replay = await self.call(args)
            dispatch.assert_awaited_once()
        self.assertEqual(pending["id"], original["id"])
        self.assertEqual(original, replay)
        self.assertTrue(replay["dispatched"])
        self.assertEqual(await self.counts(), [1, 1, 0, 1])

    async def test_interrupted_direct_dispatch_reconciles_without_automatic_relaunch(self):
        args = {"title": "Fixture direct", "idempotencyKey": "unknown-ack", "assigneeKind": "ai"}
        with patch.object(task_dispatch, "dispatch", side_effect=asyncio.CancelledError) as dispatch:
            with self.assertRaises(asyncio.CancelledError):
                await self.call(args)
            pending = await self.call(args)
            dispatch.assert_awaited_once()
        self.assertTrue(pending["pending"])
        self.assertFalse(pending["dispatched"])
        async with self.sessions() as session:
            receipt = await session.scalar(select(models.McpTaskCreateReceipt))
            task_events.record(session, receipt.task_id, ai_exec.EV_DISPATCHED,
                               {"attemptId": receipt.task_id}, actor="fixture")
            await session.commit()
        with patch.object(task_dispatch, "dispatch", side_effect=AssertionError("relaunch")):
            recovered = await self.call(args)
        self.assertTrue(recovered["dispatched"])
        self.assertEqual(await self.counts(), [1, 1, 0, 1])

    async def test_direct_launch_error_after_intent_does_not_cache_a_false_failure(self):
        args = {"title": "Fixture direct", "idempotencyKey": "late-ack", "assigneeKind": "ai"}

        async def launch(task_id, body, client, session, *, stable_dispatch_id):
            task_events.record(session, task_id, ai_exec.EV_DISPATCH_STARTED,
                               {"attemptId": stable_dispatch_id}, actor="fixture")
            await session.commit()
            raise OSError("Disconnected before the execution response")

        with patch.object(task_dispatch, "dispatch", side_effect=launch) as dispatch:
            pending = await self.call(args)
            self.assertTrue(pending["pending"])
            self.assertTrue((await self.call(args))["pending"])
            dispatch.assert_awaited_once()
        async with self.sessions() as session:
            receipt = await session.scalar(select(models.McpTaskCreateReceipt))
            self.assertIsNone(receipt.result)
            task_events.record(session, pending["id"], ai_exec.EV_DISPATCHED,
                               {"attemptId": receipt.task_id}, actor="fixture")
            await session.commit()
        self.assertTrue((await self.call(args))["dispatched"])

    async def test_http_legacy_repeat_is_bounded_to_verified_ticket(self):
        app = FastAPI()
        app.include_router(task_mcp.router)

        async def session_dependency():
            async with self.sessions() as session:
                yield session

        app.dependency_overrides[get_session] = session_dependency
        async with self.sessions() as session:
            device = await session.get(models.Client, "device")
            first, _ = device_auth.issue_mcp_ticket(device)
            next_ticket, _ = device_auth.issue_mcp_ticket(device)
        body = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
            "name": "task_create", "arguments": {"title": "Fixture legacy requirement",
                                                 "assigneeKind": "ai", "flow": "binding"},
        }}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            async def post(ticket, content):
                response = await http.post("/api/v1/mcp", json=content,
                                           headers={"Authorization": f"Bearer {ticket}"})
                self.assertEqual(response.status_code, 200)
                envelope = response.json()
                self.assertEqual(envelope["id"], content["id"])
                self.assertFalse(envelope["result"]["isError"], envelope)
                return json.loads(envelope["result"]["content"][0]["text"])

            created = await post(first, body)
            self.assertTrue(created["flowStarted"], created["warn"])
            self.assertEqual(await post(first, body), created)
            self.assertNotEqual((await post(next_ticket, body))["id"], created["id"])
            explicit = {**body, "params": {"name": "task_create", "arguments": {
                "title": "Fixture durable requirement", "idempotencyKey": "survive-ticket-renewal",
            }}}
            durable = await post(first, explicit)
            self.assertEqual(await post(next_ticket, {**explicit, "id": 22}), durable)
            async with self.sessions() as session:
                await session.execute(update(models.McpTaskCreateReceipt).where(
                    models.McpTaskCreateReceipt.legacy_until.is_not(None),
                ).values(legacy_until=1))
                await session.commit()
            independent = await post(first, body)
            self.assertNotEqual(independent["id"], created["id"])
            self.assertTrue(independent["flowStarted"], independent["warn"])
        self.assertEqual(await self.counts(), [4, 3, 3, 4])
