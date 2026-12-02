"""Manual admission fences across requests, independent sessions and interrupted handoffs."""
import asyncio
import importlib
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("AUTH_SECRET", "isolated-manual-submissions-verification")
os.environ.setdefault("ADMIN_PASS", "isolated-manual-submissions-password")

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models
from app.api import personal_schedules
from app.db import Base, get_session
from app.deps import current_client
from app.services import schedule_content, schedule_conversations, schedules

for source in (Path(__file__).parent / "app").glob("*models.py"):
    importlib.import_module("app." + source.stem)


class ManualSubmissions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        database = (Path(self.directory.name) / "test.db").as_posix()
        schema = create_engine("sqlite:///" + database)
        try:
            with schema.begin() as connection:
                connection.exec_driver_sql("BEGIN")
                Base.metadata.create_all(connection)
        finally:
            schema.dispose()
        self.engine = create_async_engine("sqlite+aiosqlite:///" + database)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as session:
            now = datetime.now(timezone.utc)
            session.add_all([models.User(id=uid, username=uid) for uid in ("alice", "bob")])
            for device, user in (("laptop", "alice"), ("mobile", "alice"), ("other", "bob")):
                session.add(models.Client(id=device, user_ref=user, auth_state="active", last_seen_at=now))
            await session.commit()
            for sid in ("daily", "separate"):
                session.add(models.AiSchedule(id=sid, title=sid, owner_client_id="laptop", created_by="alice",
                            assignee_id="local:pi", enabled=False, retry_limit=2))
            await session.commit()
        app = FastAPI()
        app.include_router(personal_schedules.router)

        async def sessions():
            async with self.sessions() as session:
                yield session

        async def device(test_device: str = Header(default="laptop"), session=Depends(get_session)):
            return await session.get(models.Client, test_device)

        app.dependency_overrides.update({get_session: sessions, current_client: device})
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.http.aclose)
        self.path = "/schedules/daily/manual-submissions/submission-a"
        self.body = {"instanceId": "worker"}

    async def runs(self):
        async with self.sessions() as session:
            return (await session.scalars(select(models.AiScheduleRun))).all()

    async def test_concurrent_retry_does_not_take_over_winning_admission(self):
        entered, release = asyncio.Event(), asyncio.Event()
        dispatches = []
        actual = schedules.run_one

        async def handoff(*args, **kwargs):
            dispatches.append(kwargs["schedule_run_id"])
            entered.set()
            await asyncio.wait_for(release.wait(), 10)
            return await actual(*args, **kwargs)

        self.assertEqual((await self.http.get(self.path)).json()["submissionState"], "absent")
        with patch.object(schedules, "run_one", handoff):
            winner = asyncio.create_task(self.http.post(self.path, json=self.body))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                observer = await self.http.get(self.path)
                rival = await self.http.post(self.path, json={"instanceId": "another-worker"})
                self.assertEqual(observer.json()["submissionState"], "pending")
                self.assertEqual(rival.json()["scheduleRunId"], observer.json()["scheduleRunId"])
                self.assertNotIn("conversationInput", rival.json())
            finally:
                release.set()
                accepted = await winner
        first = accepted.json()
        self.assertEqual(first["submissionState"], "accepted", first)
        self.assertTrue(first["conversationInput"])
        replay = (await self.http.post("/schedules/daily/run", json={**self.body, "submissionId": "submission-a"})).json()
        self.assertEqual(replay["scheduleRunId"], first["scheduleRunId"])
        self.assertEqual(replay["submissionState"], "accepted")
        self.assertNotIn("conversationInput", replay)
        self.assertEqual(dispatches, [first["scheduleRunId"]])
        self.assertEqual(len(await self.runs()), 1)
        for state in ("running", "succeeded"):
            r = await self.http.post("/automation-conversations/" + first["scheduleRunId"] + "/state",
                                     json={**self.body, "conversationId": "original", "state": state})
            self.assertEqual(r.status_code, 200)
        completed = (await self.http.get(self.path)).json()
        self.assertEqual((completed["scheduleRunState"], completed["conversationId"]), ("succeeded", "original"))

    async def test_interrupted_admission_is_observable_but_never_dispatched_again(self):
        with patch.object(schedules, "run_one", side_effect=asyncio.CancelledError) as handoff:
            with self.assertRaises(asyncio.CancelledError):
                await self.http.post(self.path, json=self.body)
            await self.engine.dispose()  # New connection and request session; only durable state survives.
            for method in ("GET", "POST"):
                result = (await self.http.request(method, self.path)).json()
                self.assertEqual(result["submissionState"], "pending")
                self.assertEqual(result["scheduleRunState"], "starting")
                self.assertNotIn("conversationInput", result)
            self.assertEqual(handoff.await_count, 1)
        self.assertEqual(len(await self.runs()), 1)

    async def test_post_commit_exception_preserves_handoff_and_never_reports_rejection(self):
        actual = schedules.run_one

        async def lose_ack(session, *args, **kwargs):
            await actual(session, *args, **kwargs)
            await session.commit()
            raise ConnectionError("lost after local handoff")

        with patch.object(schedules, "run_one", side_effect=lose_ack) as handoff:
            first = await self.http.post(self.path, json=self.body)
            self.assertEqual(first.status_code, 502)
            self.assertEqual(first.json()["detail"]["code"], "MANUAL_SUBMISSION_UNCONFIRMED")
            replay = (await self.http.post(self.path, json=self.body)).json()
            self.assertEqual(replay["submissionState"], "accepted")
            self.assertNotIn("conversationInput", replay)
            self.assertEqual(handoff.await_count, 1)
        self.assertEqual(len(await self.runs()), 1)
        async with self.sessions() as session:
            self.assertIsNone((await session.get(models.AiSchedule, "daily")).next_retry_at)

    async def test_private_content_claim_refusal_cannot_reject_an_already_accepted_submission(self):
        with patch.object(schedule_conversations, "claim", side_effect=HTTPException(403, "content unavailable")):
            response = await self.http.post(self.path, json=self.body)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "MANUAL_SUBMISSION_UNCONFIRMED")
        replay = (await self.http.post(self.path, json=self.body)).json()
        self.assertEqual(replay["submissionState"], "accepted")
        self.assertNotIn("conversationInput", replay)
        self.assertEqual(len(await self.runs()), 1)

    async def test_starting_ack_fences_competing_worker_and_lost_reply(self):
        submitted = (await self.http.post(self.path, json=self.body)).json()
        rid = submitted["scheduleRunId"]
        endpoint = "/automation-conversations/" + rid
        ack = {**self.body, "state": "starting", "conversationId": "original-chat"}
        current = (await self.http.post(endpoint + "/claim", json=self.body)).json()
        self.assertTrue(current["keyedManualSubmission"])
        self.assertEqual((await self.http.post(endpoint + "/state", json={**ack, "conversationId": ""})).status_code, 400)
        self.assertEqual((await self.http.post(endpoint + "/state", json={**ack, "instanceId": "rival"})).status_code, 409)

        async with self.sessions() as session:
            run = await session.get(models.AiScheduleRun, rid)
            run.receipt = {**run.receipt, "leaseUntil": datetime.now(timezone.utc).timestamp() - 1}
            await session.commit()
        entered, release = asyncio.Event(), asyncio.Event()
        load = schedule_content.load

        async def hold_claim(*args):
            entered.set()
            await asyncio.wait_for(release.wait(), 10)
            return await load(*args)

        with patch.object(schedule_content, "load", hold_claim):
            competitor = asyncio.create_task(self.http.post(endpoint + "/claim", json={"instanceId": "rival"}))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                confirmed = await self.http.post(endpoint + "/state", json=ack)
                self.assertEqual(confirmed.json(), {"ok": True, "scheduleRunId": rid, **ack})
            finally:
                release.set()
                raced = await competitor
        self.assertFalse(raced.json()["ok"])
        self.assertNotIn("input", raced.json())
        # Even if the original starting ACK reply was lost, another worker may only observe.
        observer = (await self.http.post(endpoint + "/claim", json={"instanceId": "rival"})).json()
        self.assertTrue(observer["observeOnly"])
        self.assertNotIn("input", observer)
        self.assertEqual((await self.http.get(self.path)).json()["conversationId"], "original-chat")
        self.assertEqual((await self.http.post(endpoint + "/state", json={**ack, "conversationId": "other"})).status_code, 409)
        await self.http.post(endpoint + "/state", json={**ack, "state": "succeeded"})
        terminal = (await self.http.post(endpoint + "/state", json=ack)).json()
        self.assertEqual(terminal, {"ok": True, "state": "succeeded"})

    async def test_rejection_keeps_failed_receipt_and_requires_distinct_fresh_submission(self):
        await self.http.put("/schedules/daily", json={"assigneeId": "runner:offline:pi"})
        refusal = await self.http.post(self.path, json=self.body)
        self.assertEqual(refusal.status_code, 502, refusal.text)
        self.assertEqual(refusal.json()["detail"]["code"], "MANUAL_SUBMISSION_REJECTED")
        await self.http.put("/schedules/daily", json={"assigneeId": "local:pi"})
        old = (await self.http.post(self.path, json=self.body)).json()
        self.assertEqual((old["submissionState"], old["code"]), ("failed", "MANUAL_SUBMISSION_REJECTED"))
        async with self.sessions() as session:
            self.assertIsNone((await session.get(models.AiSchedule, "daily")).next_retry_at)
        fresh = (await self.http.post(self.path + "-new", json=self.body)).json()
        self.assertEqual(fresh["submissionState"], "accepted")
        self.assertNotEqual(fresh["scheduleRunId"], old["scheduleRunId"])
        self.assertEqual(len(await self.runs()), 2)

    async def test_identity_scopes_legacy_and_bad_inputs(self):
        for invalid in (None, ".", ".."):
            self.assertEqual((await self.http.post("/schedules/daily/run", json={"submissionId": invalid})).status_code, 422)
        self.assertEqual((await self.http.post(self.path, json={"submissionId": "other"})).status_code, 422)
        first = (await self.http.post(self.path, json=self.body)).json()
        peer = {"test-device": "mobile"}
        self.assertEqual((await self.http.get(self.path, headers=peer)).json()["submissionState"], "absent")
        second = (await self.http.post(self.path, headers=peer, json=self.body)).json()
        separate = (await self.http.post(self.path.replace("/daily/", "/separate/"), json=self.body)).json()
        self.assertNotIn("conversationInput", (await self.http.get(self.path, headers=peer)).json())
        self.assertEqual((await self.http.get(self.path, headers={"test-device":"other"})).status_code, 404)
        ids = {result["scheduleRunId"] for result in (first, second, separate)}
        for _ in range(2):
            ids.add((await self.http.post("/schedules/daily/run", json=self.body)).json()["scheduleRunId"])
        self.assertEqual(len(ids), 5)
        self.assertEqual(len(await self.runs()), 5)
