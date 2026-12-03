"""AI acceptance requires itemized evidence; attachment existence alone does not establish success.

"""
import unittest
import sqlite3
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from contextlib import closing
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import automation_models as am, models
from app.api import tasks as api
from test_unified_requirements import _schema_template


class AcceptanceReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Clone the existing schema fixture while retaining a private in-memory database.
        memory_name = "soduwork_acceptance_" + uuid.uuid4().hex
        self._schema_anchor = sqlite3.connect(
            f"file:{memory_name}?mode=memory&cache=shared", uri=True,
        )
        self.addCleanup(self._schema_anchor.close)
        with closing(sqlite3.connect(_schema_template())) as source:
            source.backup(self._schema_anchor)
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///file:{memory_name}?mode=memory&cache=shared&uri=true",
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.session.close)
        self.actor = models.User(id="reviewer", username="reviewer", display_name="验收人")
        self.client = models.Client(id="review-device", user_ref="reviewer")
        self.task = models.Task(id="review-task", title="写作文", status="done",
                                created_by="reviewer", owner_client_id="review-device",
                                acceptance_criteria=["包含主题", "字数达标"])
        self.artifact = am.ArtifactVersion(id="artifact-1", task_id=self.task.id, seq=1,
            kind="output", checksum="fixed-checksum", state="candidate",
            manifest={"schemaVersion": "soduwork.delivery/1", "complete": True,
                      "primary": [], "problems": [], "text": "一篇待审阅的作文"})
        self.request = am.ApprovalRequest(id="approval-1", task_id=self.task.id,
            artifact_version_id=self.artifact.id, action="review", status="pending",
            required_count=1, policy_snapshot={"separationOfDuties": False},
            context={"acceptanceCriteria": ["包含主题", "字数达标"]})
        self.session.add_all([self.actor, self.client, self.task, self.artifact, self.request,
            am.ApprovalAssignment(request_id=self.request.id, user_id=self.actor.id)])
        await self.session.commit()
        self.publish = patch("app.services.task_access.publish_task", new_callable=AsyncMock)
        self.notify = patch("app.services.receipts.notify_on_close", new_callable=AsyncMock)
        self.publish_mock = self.publish.start()
        self.addCleanup(self.publish.stop)
        self.notify_mock = self.notify.start()
        self.addCleanup(self.notify.stop)

    async def asyncTearDown(self):
        """Registered cleanups also release resources when setup fails."""

    def body(self, verdict="approve"):
        return {"approvalId": "approval-1", "artifactVersionId": "artifact-1",
                "requirementVersion": 1, "report": {"verdict": verdict,
                    "summary": "已逐项复核作文", "checks": [
                        {"criterion": "criterion-1", "result": "pass", "evidence": "正文第 1 段围绕主题展开"},
                        {"criterion": "criterion-2", "result": "pass" if verdict == "approve" else "fail",
                         "evidence": "统计正文汉字得到 410 字"}]}}

    async def test_missing_report_never_approves_existing_file(self):
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, {}, self.client, self.session)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(self.request.status, "pending")
        self.assertIsNone(self.task.reviewed_at)

    async def context(self):
        return await api.task_acceptance_context(self.task.id, self.client, self.session)

    async def test_context_is_read_only_and_carries_fixed_version(self):
        before = len((await self.session.execute(select(am.ApprovalRequest))).scalars().all())
        value = await self.context()
        self.assertEqual(value["approvalId"], "approval-1")
        self.assertEqual(value["artifactVersionId"], "artifact-1")
        self.assertEqual([x["label"] for x in value["criteria"]], ["包含主题", "字数达标"])
        self.assertTrue(value["canDecide"])
        self.assertEqual(before, len((await self.session.execute(select(am.ApprovalRequest))).scalars().all()))
        self.assertIsNone(self.task.reviewed_at)

    async def test_requirement_timeline_preserves_order_full_notes_and_consumed_rework(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        notes = ["Old supplement " + "文" * 1800, "Returned changes " + "改" * 1100,
                 "Newest supplement overrides the conflicting wording"]
        self.task.note = "Current authoritative requirement"
        self.task.updated_at = start + timedelta(days=30)
        self.task.work_routing = {"reworkPending": {"feedback": "Mutable receipt must not become authority"}}
        for index, (kind, note) in enumerate(zip(
                ("execution.instructions", "release.rejected", "execution.instructions"), notes)):
            self.session.add(models.TaskEvent(id="ordered-" + str(index), task_id=self.task.id,
                kind=kind, at=start + timedelta(microseconds=index + 1), detail={
                    "note": note, "action": "review", "privateRuntime": "must-not-enter-timeline"}))
        self.session.add(models.TaskEvent(task_id=self.task.id, kind="release.rejected",
            at=start + timedelta(seconds=1), detail={"action": "deploy", "note": "Not a business rework instruction"}))
        await self.session.commit()
        artifact = deepcopy(self.artifact.manifest)
        context = await self.context()
        timeline = context["requirementTimeline"]
        self.assertTrue(timeline["executionContextIncluded"])
        self.assertEqual([row["kind"] for row in timeline["rows"]], ["requirement", "supplement", "rework", "supplement"])
        self.assertEqual([row["text"] for row in timeline["rows"][1:]], notes)
        self.assertIsNone(timeline["rows"][0]["at"], "Task.updated_at is not a definition edit timestamp")
        self.assertEqual([row["at"] for row in timeline["rows"][1:]],
                         [(start + timedelta(microseconds=index + 1)).isoformat() for index in range(3)])
        self.assertNotIn("privateRuntime", str(timeline))
        self.assertNotIn("Mutable receipt", str(timeline))
        self.assertEqual(timeline["revision"], context["requirementTimelineRevision"])
        self.assertEqual((await self.context())["requirementTimelineRevision"], timeline["revision"])
        self.assertEqual(self.artifact.manifest, artifact)
        self.assertEqual([row["id"] for row in context["criteria"]], ["criterion-1", "criterion-2"])

    async def test_assignment_alone_does_not_acquire_private_execution_instruction_history(self):
        self.task.created_by = "another-user"
        self.task.owner_client_id = "another-device"
        self.task.requirement_content = {"title": "Public requirement", "note": "Public baseline"}
        self.task.note = "Private execution context"
        self.session.add(models.TaskEvent(task_id=self.task.id, kind="execution.instructions",
            detail={"note": "Private supplement"}))
        self.session.add(models.TaskEvent(task_id=self.task.id, kind="release.rejected",
            detail={"action": "review", "note": "Private previous rework"}))
        await self.session.commit()
        with self.assertRaises(HTTPException) as caught:
            await self.context()
        self.assertEqual(caught.exception.status_code, 403)
        from app.services import requirement_timeline
        timeline = await requirement_timeline.packet(self.session, self.client, self.task)
        self.assertFalse(timeline["executionContextIncluded"])
        self.assertEqual(len(timeline["rows"]), 1)
        self.assertIn("Public baseline", timeline["rows"][0]["text"])
        self.assertNotIn("Private", str(timeline))

    async def test_timeline_revision_rejects_changed_instructions_without_mutating_fixed_evidence(self):
        context = await self.context()
        body = {**self.body(), "requirementTimelineRevision": context["requirementTimelineRevision"]}
        self.session.add(models.TaskEvent(task_id=self.task.id, kind="execution.instructions",
            detail={"note": "A newly arranged clarification"}))
        await self.session.commit()
        artifact = deepcopy(self.artifact.manifest)
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.request.status, "pending")
        self.assertEqual(self.artifact.manifest, artifact)
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 0)
        body["requirementTimelineRevision"] = (await self.context())["requirementTimelineRevision"]
        self.assertTrue((await api.auto_review_task_artifact(self.task.id, body, self.client, self.session))["closed"])

    async def test_completed_rejection_retry_is_idempotent_after_its_feedback_changes_the_timeline(self):
        body = {**self.body("reject"), "requirementTimelineRevision": (await self.context())["requirementTimelineRevision"]}
        first = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertEqual(first["verdict"], "rejected")
        repeated = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(repeated["already"])
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 1)

    async def test_saved_definition_creation_and_edit_have_real_times_without_using_execution_metadata(self):
        from app.services import requirement_timeline, tasks
        created = await tasks.create_task(self.session, self.client.id,
            {"title": "A new requirement", "note": "Original business requirement", "status": "todo"})
        task = await self.session.get(models.Task, created["id"])
        first = await requirement_timeline.packet(self.session, self.client, task)
        self.assertIsNotNone(first["rows"][0]["at"])
        await tasks.update_task(self.session, self.client.id, task.id,
            {"priority": "high", "tags": ["metadata"], "requirementVersion": task.requirement_version})
        metadata = await requirement_timeline.packet(self.session, self.client, task)
        self.assertEqual(metadata["rows"][0]["at"], first["rows"][0]["at"],
                         "Metadata versions retain the actual earlier definition time")
        self.session.add(models.TaskEvent(task_id=task.id, kind="execution.instructions",
            detail={"note": "Earlier supplementary instruction"}))
        await self.session.commit()
        changed = await tasks.update_task(self.session, self.client.id, task.id,
            {"note": "The latest edited business requirement", "requirementVersion": task.requirement_version})
        self.assertIsNotNone(changed)
        packet = await requirement_timeline.packet(self.session, self.client, task)
        self.assertEqual([row["kind"] for row in packet["rows"]], ["supplement", "requirement"])
        self.assertIn("latest edited", packet["rows"][-1]["text"])
        self.assertIsNotNone(packet["rows"][-1]["at"])
        await tasks.update_task(self.session, self.client.id, task.id,
            {"acceptanceCriteria": ["The latest definition criterion"], "requirementVersion": task.requirement_version})
        criteria = next(row for row in (await requirement_timeline.packet(self.session, self.client, task))["rows"]
                        if row["kind"] == "requirement")
        self.assertIn("The latest definition criterion", criteria["text"])
        self.assertIsNotNone(criteria["at"])
        # A body returning to an older value without a matching version receipt is not proof of its edit time.
        task.note = "Original business requirement"
        task.requirement_version += 1
        await self.session.commit()
        unknown = next(row for row in (await requirement_timeline.packet(self.session, self.client, task))["rows"]
                       if row["kind"] == "requirement")
        self.assertIsNone(unknown["at"])

    async def test_definition_receipts_keep_only_public_business_content_and_shared_edits(self):
        from app.services import requirement_timeline, task_requirements
        task = models.Task(id="public-definition", title="Private execution title", note="Private execution notes",
            status="todo", created_by=self.actor.id, owner_client_id="different-device",
            requirement_content={"title": "Public requirement", "note": "Public original"}, requirement_version=1)
        self.session.add(task)
        await self.session.flush()
        await requirement_timeline.record_definition(self.session, task)
        await self.session.commit()
        await task_requirements.update_shared(self.session, self.client, task,
            {"note": "Public edited requirement", "requirementVersion": 1})
        events = (await self.session.scalars(select(models.TaskEvent).where(
            models.TaskEvent.task_id == task.id, models.TaskEvent.kind == requirement_timeline.DEFINITION))).all()
        self.assertEqual(len(events), 2)
        self.assertNotIn("Private execution", str([event.detail for event in events]))
        timeline = await requirement_timeline.packet(self.session, self.client, task)
        self.assertIn("Public edited", timeline["rows"][0]["text"])
        self.assertIsNotNone(timeline["rows"][0]["at"])

    async def test_malformed_timeline_revision_never_writes_an_approval(self):
        for revision in (None, "", "not-a-revision", {"revision": "0" * 64}):
            with self.assertRaises(HTTPException) as caught:
                await api.auto_review_task_artifact(self.task.id,
                    {**self.body(), "requirementTimelineRevision": revision}, self.client, self.session)
            self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(self.request.status, "pending")
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 0)

    async def test_direct_creator_context_does_not_create_ticket(self):
        await self.session.delete(self.request)
        await self.session.commit()
        value = await self.context()
        self.assertEqual(value["approvalId"], "direct:review-task")
        self.assertEqual(len((await self.session.execute(select(am.ApprovalRequest))).scalars().all()), 0)
        body = self.body()
        body["approvalId"] = value["approvalId"]
        result = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertEqual(result["verdict"], "approved")

    async def test_reject_records_evidence_and_waits_for_executor_rework(self):
        result = await api.auto_review_task_artifact(self.task.id, self.body("reject"), self.client, self.session)
        self.assertEqual(result["verdict"], "rejected")
        # Review feedback remains actionable without authorizing a new model run.
        # With a real conversation/reference, resume_after_rejection returns the task to doing.
        self.assertTrue(result["rework"]["waitingForExecutor"])
        self.assertEqual(self.task.work_routing["reworkPending"]["state"], "awaiting_executor")
        self.assertTrue(self.task.work_routing.get("reworkPending"))
        self.assertIsNone(self.task.reviewed_at)
        events = (await self.session.execute(select(models.TaskEvent).where(
            models.TaskEvent.kind == "artifact.auto_reviewed"))).scalars().all()
        self.assertEqual(events[0].detail["report"]["verdict"], "reject")

    async def test_approve_publishes_reviewed_task_snapshot_for_source_conversation(self):
        result = await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        self.assertEqual(result["verdict"], "approved")
        self.assertTrue(self.publish_mock.await_args, "auto acceptance must publish a task update")
        args = self.publish_mock.await_args.args
        self.assertEqual(args[1].id, self.task.id)
        self.assertEqual(args[2], "task.updated")
        payload = self.publish_mock.await_args.args[3]
        self.assertIsNotNone(payload.get("reviewedAt"),
                             "the source conversation needs the reviewed marker to hide its card")
        self.assertEqual(payload.get("status"), "done")

    async def test_approve_is_idempotent_for_same_reviewer(self):
        result = await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        self.assertEqual(result["verdict"], "approved")
        self.assertIsNotNone(self.task.reviewed_at)
        repeated = await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        self.assertTrue(repeated["already"])
        self.assertEqual(len((await self.session.execute(select(am.ApprovalDecision))).scalars().all()), 1)

    async def test_duplicate_decision_violates_unique_constraint(self):
        # Multi-worker SQLite deployments run FOR UPDATE as a no-op, so two
        # transactions can pass the prior-decision check before either commits.
        # The (request_id, user_id) unique index is the structural backstop.
        from sqlalchemy.exc import IntegrityError
        self.session.add(am.ApprovalDecision(request_id=self.request.id, user_id=self.actor.id,
                                             user_name="验收人", decision="approve", note="first"))
        await self.session.commit()
        self.session.add(am.ApprovalDecision(request_id=self.request.id, user_id=self.actor.id,
                                             user_name="验收人", decision="reject", note="second"))
        with self.assertRaises(IntegrityError):
            await self.session.commit()
        await self.session.rollback()
        decisions = (await self.session.execute(select(am.ApprovalDecision))).scalars().all()
        self.assertEqual([d.note for d in decisions], ["first"])

    async def test_pending_request_reports_duplicate_decision_without_state_change(self):
        from app.services import release_control
        self.request.required_count = 2
        first = await release_control.decide(self.session, self.task, self.actor, action="review",
                                             decision="approve", note="first",
                                             artifact_version_id=self.artifact.id)
        self.assertTrue(first["ok"])
        second = await release_control.decide(self.session, self.task, self.actor, action="review",
                                              decision="approve", note="second",
                                              artifact_version_id=self.artifact.id)
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "duplicate")
        self.assertEqual(self.request.status, "pending")
        self.assertEqual(len((await self.session.execute(select(am.ApprovalDecision))).scalars().all()), 1)

    async def test_report_requires_exact_criteria_and_evidence(self):
        for change in ("missing", "empty-evidence", "contradictory", "unknown", "duplicate"):
            with self.subTest(change=change):
                body = self.body()
                checks = body["report"]["checks"]
                if change == "missing": checks.pop()
                elif change == "empty-evidence": checks[0]["evidence"] = " "
                elif change == "contradictory": checks[0]["result"] = "fail"
                elif change == "unknown": checks[0]["criterion"] = "未约定标准"
                else: checks[1]["criterion"] = checks[0]["criterion"]
                with self.assertRaises(HTTPException) as caught:
                    await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
                self.assertEqual(caught.exception.status_code, 422)
                self.assertEqual(self.request.status, "pending")

    async def prepare_review_only_actor(self):
        self.task.created_by = "creator"
        self.task.owner_client_id = "executor-device"
        self.task.owner_user_id = self.task.assignee_user_id = "executor"
        self.task.requirement_content = {"title": "Public requirement", "note": "Public brief"}
        self.task.note = "Private execution instruction"
        self.task.work_routing = {"executionContext": {"note": "Private runtime configuration"}}
        self.artifact.checksum = "a" * 64
        self.request.policy_snapshot = {"reviewRoutingVersion": 2, "separationOfDuties": False}
        self.session.add(models.Attachment(id="private-process", task_id=self.task.id,
            filename="Private process.txt", role="process", size=7, evidence_meta={"sha256": "b" * 64}))
        await self.session.commit()

    async def test_review_only_actor_can_cite_fixed_evidence_and_retry_without_execution_access(self):
        await self.prepare_review_only_actor()
        context = await self.context()
        self.assertTrue(context["canDecide"])
        self.assertFalse(context["task"]["canViewExecution"])
        self.assertEqual(context["task"]["note"], "Public brief")
        self.assertNotIn("workRouting", context["task"])
        self.assertEqual(context["optionalAttachments"], [])
        ref = {"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": "a" * 64}
        self.assertEqual(context["evidenceRefOptions"], [ref])
        body = self.body()
        body["report"]["checks"][0]["evidenceRefs"] = [ref]
        result = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(result["closed"])
        self.assertFalse(result["task"]["canViewExecution"])
        self.assertNotIn("workRouting", result["task"])
        repeated = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(repeated["already"])
        self.assertEqual(repeated["task"]["note"], "Public brief")
        self.assertNotIn("workRouting", repeated["task"])
        saved = self.request.context["aiAcceptanceReports"][self.actor.id]["report"]
        self.assertEqual(saved["checks"][0]["evidenceRefs"], [ref])
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 1)

    async def test_review_only_actor_cannot_cite_private_process_evidence_or_changed_fingerprint(self):
        await self.prepare_review_only_actor()
        for ref in ({"kind": "file", "ref": "private-process", "fingerprint": "b" * 64},
                    {"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": "c" * 64}):
            with self.subTest(ref=ref):
                body = self.body()
                body["report"]["checks"][0]["evidenceRefs"] = [ref]
                with self.assertRaises(HTTPException) as caught:
                    await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
                self.assertEqual(caught.exception.status_code, 422)
                self.assertNotIn("Private", str(caught.exception.detail))
                self.assertEqual(self.request.status, "pending")
        self.assertIsNone(self.task.reviewed_at)
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 0)

    async def test_report_retains_per_check_references_to_the_fixed_artifact(self):
        self.artifact.checksum = "a" * 64
        await self.session.commit()
        body = self.body()
        refs = [{"kind": "text", "ref": "artifact:artifact-1:text",
                 "fingerprint": self.artifact.checksum, "note": "Checked the fixed essay"}]
        body["report"]["checks"][0]["evidenceRefs"] = refs
        result = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(result["closed"])
        saved = self.request.context["aiAcceptanceReports"][self.actor.id]["report"]
        self.assertEqual(saved["checks"][0].get("evidenceRefs"), refs)
        event = await self.session.scalar(select(models.TaskEvent).where(
            models.TaskEvent.kind == "artifact.auto_reviewed"))
        self.assertEqual(event.detail["report"]["checks"][0].get("evidenceRefs"), refs)

    async def test_unresolvable_evidence_reference_never_writes_an_approval(self):
        body = self.body()
        body["report"]["checks"][0]["evidenceRefs"] = [
            {"kind": "file", "ref": "missing-attachment", "fingerprint": "a" * 64}]
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(caught.exception.detail["parameters"]["path"],
                         ["report", "checks", 0, "evidenceRefs", 0])
        self.assertEqual(self.request.status, "pending")
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 0)

    async def test_text_only_legacy_report_and_missing_digest_remain_usable(self):
        self.artifact.checksum = ""
        await self.session.commit()
        context = await self.context()
        self.assertEqual(context["evidenceRefOptions"], [])
        self.assertTrue(context["evidence"], "Historical material remains available")
        body = self.body()
        result = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(result["closed"])
        saved = self.request.context["aiAcceptanceReports"][self.actor.id]["report"]
        self.assertNotIn("evidenceRefs", saved["checks"][0])
        self.assertEqual(saved["checks"][0]["evidence"], body["report"]["checks"][0]["evidence"])
        self.assertTrue((await api.auto_review_task_artifact(self.task.id, body, self.client, self.session))["already"])

    async def test_reference_requires_the_current_type_and_fingerprint(self):
        self.artifact.checksum = "a" * 64
        await self.session.commit()
        for ref in ({"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": "b" * 64},
                    {"kind": "file", "ref": "artifact:artifact-1:text", "fingerprint": "a" * 64},
                    {"kind": "text", "ref": "artifact:older-artifact:text", "fingerprint": "a" * 64}):
            with self.subTest(ref=ref):
                body = self.body()
                body["report"]["checks"][0]["evidenceRefs"] = [ref]
                with self.assertRaises(HTTPException) as caught:
                    await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
                self.assertEqual(caught.exception.status_code, 422)
                self.assertEqual(self.request.status, "pending")
        self.assertIsNone(self.task.reviewed_at)
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 0)

    async def test_malformed_reference_fields_are_rejected_at_their_report_location(self):
        valid = {"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": "a" * 64}
        cases = [None, {}, "not-an-array", [None], [{**valid, "kind": []}],
                 [{**valid, "kind": "log"}], [{**valid, "ref": " "}],
                 [{**valid, "fingerprint": None}], [{**valid, "fingerprint": "not-a-digest"}],
                 [{**valid, "note": {"private": "not-a-note"}}], [{**valid, "note": "x" * 1001}],
                 [{**valid, "lineRange": "L1-L2"}], [valid, valid], [valid] * 21]
        for refs in cases:
            with self.subTest(refs=refs):
                body = self.body()
                body["report"]["checks"][0]["evidenceRefs"] = refs
                with self.assertRaises(HTTPException) as caught:
                    await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
                self.assertEqual(caught.exception.status_code, 422)
                self.assertEqual(caught.exception.detail["parameters"]["path"][:4],
                                 ["report", "checks", 0, "evidenceRefs"])
        self.assertEqual(self.request.status, "pending")
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 0)

    async def test_reference_to_another_tasks_attachment_is_not_resolved_or_disclosed(self):
        self.session.add(models.Attachment(id="other-file", task_id="private-task",
            filename="Private document.md", size=7, role="output",
            evidence_meta={"sha256": "a" * 64}))
        await self.session.commit()
        body = self.body()
        body["report"]["checks"][0]["evidenceRefs"] = [
            {"kind": "file", "ref": "other-file", "fingerprint": "a" * 64}]
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertNotIn("Private document", str(caught.exception.detail))
        self.assertNotIn("other-file", str(caught.exception.detail))
        self.assertEqual(self.request.status, "pending")

    async def test_context_offers_only_matching_frozen_attachment_versions(self):
        row = models.Attachment(id="fixed-file", task_id=self.task.id, filename="Essay.md",
            content_type="text/plain", role="output", size=7, source_ref="essay-round",
            evidence_meta={"sha256": "b" * 64, "verification": {"state": "passed"}})
        entry = {"id": row.id, "name": row.filename, "sha256": "b" * 64, "size": 7,
                 "category": "primary", "role": "output", "sourceRef": row.source_ref}
        self.artifact.source_ref = row.source_ref
        self.artifact.checksum = "a" * 64
        self.artifact.kind = "files"
        self.artifact.manifest = {"complete": True, "files": [entry], "primary": [entry], "problems": []}
        self.session.add_all([row, models.Attachment(id="old-file", task_id=self.task.id,
            filename="Essay.md", role="output", size=7, source_ref="prior-round",
            evidence_meta={"sha256": "c" * 64})])
        await self.session.commit()
        original = deepcopy(self.artifact.manifest)
        refs = (await self.context())["evidenceRefOptions"]
        fixed = {"kind": "file", "ref": row.id, "fingerprint": "b" * 64}
        self.assertIn(fixed, refs)
        self.assertFalse(any(ref["ref"] == "old-file" for ref in refs))
        self.assertEqual(self.artifact.manifest, original)
        # Replacing the recorded digest must not silently retarget a frozen citation.
        row.evidence_meta = {**row.evidence_meta, "sha256": "d" * 64}
        await self.session.commit()
        self.assertFalse(any(ref["ref"] == row.id for ref in (await self.context())["evidenceRefOptions"]))
        body = self.body()
        body["report"]["checks"][0]["evidenceRefs"] = [fixed]
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(self.request.status, "pending")

    async def test_empty_reference_list_and_direct_retry_remain_compatible(self):
        await self.session.delete(self.request)
        self.artifact.checksum = "a" * 64
        await self.session.commit()
        body = self.body()
        body["approvalId"] = (await self.context())["approvalId"]
        body["report"]["checks"][0]["evidenceRefs"] = [
            {"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": "a" * 64}]
        body["report"]["checks"][1]["evidenceRefs"] = []
        first = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(first["closed"])
        repeated = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(repeated["already"])
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 1)

    async def test_fixed_code_commit_is_offered_without_inventing_an_attachment_digest(self):
        self.artifact.kind = "code"
        self.artifact.commit_sha = "c" * 40
        self.artifact.checksum = ""
        await self.session.commit()
        refs = (await self.context())["evidenceRefOptions"]
        self.assertEqual(refs, [{"kind": "commit", "ref": "artifact:artifact-1:commit", "fingerprint": "c" * 40}])

    async def test_direct_retry_accepts_omitted_refs_then_empty_arrays(self):
        await self.session.delete(self.request)
        await self.session.commit()
        body = self.body()
        body["approvalId"] = (await self.context())["approvalId"]
        first = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(first["closed"])
        request = await self.session.get(am.ApprovalRequest, first["request"]["id"])
        original_report = deepcopy(request.context["aiAcceptanceReports"][self.actor.id]["report"])
        repeated_body = deepcopy(body)
        for check in repeated_body["report"]["checks"]:
            check["evidenceRefs"] = []
        repeated = await api.auto_review_task_artifact(self.task.id, repeated_body, self.client, self.session)
        self.assertTrue(repeated["already"])
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 1)
        request = await self.session.get(am.ApprovalRequest, first["request"]["id"])
        saved = request.context["aiAcceptanceReports"][self.actor.id]["report"]
        self.assertEqual(saved, original_report)
        self.assertNotIn("evidenceRefs", saved["checks"][0])

    async def test_direct_retry_accepts_empty_arrays_then_omitted_refs(self):
        await self.session.delete(self.request)
        await self.session.commit()
        body = self.body()
        body["approvalId"] = (await self.context())["approvalId"]
        for check in body["report"]["checks"]:
            check["evidenceRefs"] = []
        first = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(first["closed"])
        request = await self.session.get(am.ApprovalRequest, first["request"]["id"])
        original_report = deepcopy(request.context["aiAcceptanceReports"][self.actor.id]["report"])
        repeated_body = deepcopy(body)
        for check in repeated_body["report"]["checks"]:
            check.pop("evidenceRefs")
        repeated = await api.auto_review_task_artifact(self.task.id, repeated_body, self.client, self.session)
        self.assertTrue(repeated["already"])
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 1)
        request = await self.session.get(am.ApprovalRequest, first["request"]["id"])
        saved = request.context["aiAcceptanceReports"][self.actor.id]["report"]
        self.assertEqual(saved, original_report)
        self.assertEqual(saved["checks"][0]["evidenceRefs"], [])

    async def test_direct_retry_still_rejects_changed_reference_or_evidence(self):
        await self.session.delete(self.request)
        self.artifact.checksum = "a" * 64
        await self.session.commit()
        body = self.body()
        body["approvalId"] = (await self.context())["approvalId"]
        body["report"]["checks"][0]["evidenceRefs"] = [
            {"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": "a" * 64}]
        first = await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertTrue(first["closed"])
        request = await self.session.get(am.ApprovalRequest, first["request"]["id"])
        original_report = deepcopy(request.context["aiAcceptanceReports"][self.actor.id]["report"])
        changed_refs = deepcopy(body)
        changed_refs["report"]["checks"][0]["evidenceRefs"][0]["fingerprint"] = "b" * 64
        removed_refs = deepcopy(body)
        removed_refs["report"]["checks"][0]["evidenceRefs"] = []
        changed_evidence = deepcopy(body)
        changed_evidence["report"]["checks"][0]["evidence"] = "Changed substantive evidence."
        changed_summary = deepcopy(body)
        changed_summary["report"]["summary"] = "Changed acceptance summary."
        changed_verdict = deepcopy(body)
        changed_verdict["report"]["verdict"] = "reject"
        changed_verdict["report"]["checks"][0]["result"] = "fail"
        for changed in (changed_refs, removed_refs, changed_evidence, changed_summary, changed_verdict):
            with self.subTest(report=changed["report"]):
                with self.assertRaises(HTTPException) as caught:
                    await api.auto_review_task_artifact(self.task.id, changed, self.client, self.session)
                self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 1)
        self.assertEqual(request.context["aiAcceptanceReports"][self.actor.id]["report"], original_report)

    async def test_committed_countersign_retry_keeps_its_report_after_cited_attachment_is_removed(self):
        row = models.Attachment(id="reviewed-file", task_id=self.task.id, filename="Essay.md",
            content_type="text/plain", role="output", size=7,
            evidence_meta={"sha256": "a" * 64, "verification": {"state": "passed"}})
        entry = {"id": row.id, "name": row.filename, "sha256": "a" * 64, "size": 7,
                 "role": "output", "category": "primary", "validation": {"state": "passed"}}
        self.session.add(row)
        self.artifact.kind = "files"
        self.artifact.manifest = {"schemaVersion": "soduwork.delivery/1", "complete": True,
                                  "files": [entry], "primary": [entry], "problems": []}
        self.request.required_count = 2
        await self.session.commit()
        body = self.body()
        refs = [{"kind": "file", "ref": row.id, "fingerprint": "a" * 64}]
        body["report"]["checks"][0]["evidenceRefs"] = refs
        self.assertEqual((await api.auto_review_task_artifact(self.task.id, body, self.client, self.session))["verdict"], "pending")
        await self.session.delete(row)
        await self.session.commit()
        self.assertTrue((await api.auto_review_task_artifact(self.task.id, body, self.client, self.session))["already"])
        saved = self.request.context["aiAcceptanceReports"][self.actor.id]["report"]
        self.assertEqual(saved["checks"][0]["evidenceRefs"], refs)
        self.assertEqual(len((await self.session.scalars(select(am.ApprovalDecision))).all()), 1)

    async def test_legacy_attachment_without_a_frozen_digest_is_still_readable(self):
        row = models.Attachment(id="legacy-file", task_id=self.task.id, filename="Legacy.md",
            content_type="text/plain", uploaded_by="agent:old", size=7, role="input")
        self.artifact.kind = "files"
        self.artifact.manifest = {"files": [{"id": row.id, "name": row.filename}], "complete": True}
        self.session.add(row)
        await self.session.commit()
        context = await self.context()
        self.assertEqual(context["attachmentIds"], [row.id])
        self.assertTrue(any(item["attachmentId"] == row.id for item in context["evidence"] if "attachmentId" in item))
        self.assertFalse(any(ref["ref"] == row.id for ref in context["evidenceRefOptions"]))

    async def test_stale_definition_or_artifact_cannot_be_approved(self):
        for field, value in (("requirementVersion", 999), ("artifactVersionId", "older"), ("approvalId", "another")):
            with self.subTest(field=field):
                body = self.body()
                body[field] = value
                with self.assertRaises(HTTPException) as caught:
                    await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
                self.assertEqual(caught.exception.status_code, 409)
                self.assertIsNone(self.task.reviewed_at)

    async def test_unrelated_user_cannot_reuse_approved_result(self):
        await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        stranger = models.User(id="stranger", username="stranger")
        device = models.Client(id="stranger-device", user_ref="stranger")
        self.session.add_all([stranger, device])
        await self.session.commit()
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, self.body(), device, self.session)
        self.assertEqual(caught.exception.status_code, 403)

    async def test_cancelled_task_cannot_be_reviewed(self):
        self.task.status = "cancel"
        await self.session.commit()
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        self.assertEqual(caught.exception.status_code, 409)

    async def test_countersign_does_not_close_on_one_vote(self):
        self.request.required_count = 2
        await self.session.commit()
        result = await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        self.assertEqual(result["verdict"], "pending")
        self.assertFalse(result["closed"])
        self.assertIsNone(self.task.reviewed_at)

    async def test_direct_alias_cannot_take_over_existing_ticket(self):
        body = self.body()
        body["approvalId"] = "direct:" + self.task.id
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, body, self.client, self.session)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.request.status, "pending")

    async def test_context_excludes_historical_outputs_even_with_same_filename(self):
        rows = [models.Attachment(id=aid, task_id=self.task.id, filename="作文.md", content_type="text/markdown",
                                  size=12, role=role, uploaded_by=by, storage_key=aid)
                for aid, role, by in (("input", "input", "review-device"), ("current", "output", "agent:pi"),
                                      ("history", "output", "agent:pi"), ("legacy", "input", "agent:pi"))]
        self.session.add_all(rows)
        self.artifact.manifest = {**self.artifact.manifest, "primary": [{"id": "current"}]}
        await self.session.commit()
        value = await self.context()
        self.assertEqual(set(value["attachmentIds"]), {"current"})
        self.assertIn("input", {row["id"] for row in value["optionalAttachments"]})
        self.assertTrue(all("ticket=" in row["url"] for row in value["attachments"]))

    async def test_team_visibility_does_not_grant_acceptance_evidence(self):
        user = models.User(id="colleague", username="colleague", org_id="team")
        device = models.Client(id="colleague-device", user_ref="colleague")
        self.task.shared_org_id = "team"
        self.session.add_all([user, device])
        await self.session.commit()
        with self.assertRaises(HTTPException) as caught:
            await api.task_acceptance_context(self.task.id, device, self.session)
        self.assertEqual(caught.exception.status_code, 403)

    async def test_done_is_not_acceptance_and_approved_orphan_cannot_reapprove(self):
        self.assertIsNone(self.task.reviewed_at)
        result = await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        self.assertTrue(result["closed"])
        await self.session.delete(self.request)
        await self.session.commit()
        with self.assertRaises(HTTPException) as caught:
            await self.context()
        self.assertEqual(caught.exception.status_code, 409)

    async def test_older_pending_ticket_blocks_direct_shortcut(self):
        self.artifact.seq = 2
        self.request.artifact_version_id = "historical-artifact"
        await self.session.commit()
        with self.assertRaises(HTTPException) as caught:
            await self.context()
        self.assertEqual(caught.exception.status_code, 409)

    async def test_empty_criteria_requires_manual_review(self):
        self.task.acceptance_criteria = []
        self.request.context = {}
        await self.session.commit()
        self.assertEqual((await self.context())["criteria"], [])
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(self.task.id, self.body(), self.client, self.session)
        self.assertEqual(caught.exception.status_code, 422)

    async def test_review_bundle_uses_only_fixed_deliverables_and_keeps_context_read_only(self):
        import hashlib
        import io
        import zipfile
        from app.api.delivery import artifacts_zip
        contents = {'html': b'<html><body>Final</body></html>', 'css': b'body{color:red}'}
        rows = [models.Attachment(id=key, task_id=self.task.id,
                    filename='index.html' if key == 'html' else 'assets/style.css',
                    content_type='text/html' if key == 'html' else 'text/css',
                    size=len(data), role='output', storage_key=key, uploaded_by='agent:pi',
                    evidence_meta={'sha256': hashlib.sha256(data).hexdigest(), 'verification': {'state':'passed'}})
                for key, data in contents.items()]
        rows += [models.Attachment(id=key, task_id=self.task.id, filename=key+'.png',
                    content_type='image/png', size=4, role=role, storage_key=key)
                 for key, role in [('capture','verification'),('process','process'),('input','input')]]
        self.session.add_all(rows)
        manifest = {**self.artifact.manifest, 'primary':[{'id':'html'}], 'supporting':[{'id':'css'}]}
        self.artifact.manifest = manifest
        await self.session.commit()
        before = len((await self.session.execute(select(models.Attachment))).scalars().all())
        value = await self.context()
        self.assertEqual(set(value['attachmentIds']), {'html','css'})
        self.assertEqual({row['id'] for row in value['optionalAttachments']}, {'capture','process','input'})
        self.assertEqual(value['deliveryBundle']['artifactVersionId'],self.artifact.id)
        self.assertEqual(value['deliveryBundle']['fileCount'],2)
        with patch('app.services.storage.get',side_effect=lambda key, backend: contents[key]):
            response = await artifacts_zip(self.task.id,self.artifact.id,self.client,self.session)
            data = b''.join([chunk async for chunk in response.body_iterator])
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(set(archive.namelist()), {'index.html','assets/style.css'})
            self.assertEqual(archive.read('index.html'), contents['html'])
        self.assertEqual(response.headers['X-Artifact-SHA256'],hashlib.sha256(data).hexdigest())
        from urllib.parse import unquote
        self.assertEqual(value['deliveryBundle']['filename'],
                         unquote(response.headers['Content-Disposition'].split("''")[1]))
        self.assertEqual(before,len((await self.session.execute(select(models.Attachment))).scalars().all()))
        self.assertEqual(self.artifact.manifest,manifest)

    async def test_single_zip_is_bound_as_the_review_deliverable_without_extra_bundle(self):
        self.session.add(models.Attachment(id='only-zip', task_id=self.task.id,
            filename='完整产出-site.zip', role='output', size=512, storage_key='site'))
        self.artifact.manifest = {**self.artifact.manifest, 'primary': [{'id': 'only-zip'}]}
        await self.session.commit()
        value = await self.context()
        self.assertEqual(value['attachmentIds'], ['only-zip'])
        self.assertIsNone(value['deliveryBundle'])

    async def test_missing_frozen_file_never_silently_reduces_review_input(self):
        self.artifact.manifest = {**self.artifact.manifest,'primary':[{'id':'deleted'}]}
        await self.session.commit()
        with self.assertRaises(HTTPException) as caught:
            await self.context()
        self.assertEqual(caught.exception.status_code,502)
    async def test_frozen_legacy_role_default_remains_a_deliverable(self):
        self.session.add(models.Attachment(id='legacy-fixed',task_id=self.task.id,
            filename='screenshot.png',role='input',uploaded_by='agent:legacy',size=4,storage_key='old'))
        self.artifact.manifest={**self.artifact.manifest,'primary':[{'id':'legacy-fixed'}]}
        await self.session.commit()
        self.assertEqual((await self.context())['attachmentIds'],['legacy-fixed'])


class DeliveryCategoryApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_windows_paths_keep_explicit_delivery_categories(self):
        import io
        from fastapi import UploadFile
        from unittest.mock import MagicMock

        session = MagicMock()
        session.execute = AsyncMock(return_value=MagicMock())
        task = models.Task(id='category-task', owner_client_id='category-client')
        session.execute.return_value.scalar_one_or_none.return_value = task
        with patch('app.services.conversation_turns.deliver_artifacts', new_callable=AsyncMock) as ingest:
            await api.conversation_task_delivery(
                task.id, files=[UploadFile(io.BytesIO(b'final report'), filename='test-report.txt')],
                conversation_id='conversation', turn_id='turn', paths=['assets\\test-report.txt'],
                categories=['primary'], model='test', outcome='completed',
                declared_paths=['assets\\test-report.txt'],
                replacements={'assets/test-report.txt': ['assets/prior-report.txt']},
                client=models.Client(id='category-client'), session=session)
        self.assertEqual(ingest.await_args.kwargs['declared_paths'], {'assets/test-report.txt'})
        self.assertEqual(ingest.await_args.kwargs['replacements'], {'assets/test-report.txt': ['assets/prior-report.txt']})
        self.assertEqual(ingest.await_args.kwargs['categories'], {'assets/test-report.txt': 'primary'})
        self.assertEqual(ingest.await_args.kwargs['files'][0][0], 'assets/test-report.txt')

    async def test_invalid_category_cannot_reach_ingestion(self):
        import io
        from fastapi import UploadFile
        from unittest.mock import MagicMock

        session = MagicMock()
        session.execute = AsyncMock(return_value=MagicMock())
        session.execute.return_value.scalar_one_or_none.return_value = models.Task(id='category-task')
        with patch('app.services.conversation_turns.deliver_artifacts', new_callable=AsyncMock) as ingest:
            with self.assertRaises(HTTPException) as caught:
                await api.conversation_task_delivery(
                    'category-task', files=[UploadFile(io.BytesIO(b'final'), filename='result.txt')],
                    conversation_id='conversation', turn_id='turn', paths=['result.txt'],
                    categories=['unknown'], model='test', outcome='completed',
                    client=models.Client(id='category-client'), session=session)
        self.assertEqual(caught.exception.status_code, 422)
        ingest.assert_not_awaited()
