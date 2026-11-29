"""Acceptance reports may cite fixed gate evidence only through the frozen #572 format.

Each reference is a wire object {kind, ref, fingerprint} with an optional note.
Unknown, malformed, cross-task or changed references fail before a new decision
is written; omitted evidenceRefs and an empty array are equivalent on retries.
"""
import sqlite3
import unittest
import uuid
from contextlib import closing
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import automation_models as am, models
from app.api import tasks as api
from app.services import acceptance_evidence_refs, task_acceptance_review
from test_unified_requirements import _schema_template

_SHA = "a" * 64
_OTHER_SHA = "b" * 64


def _ref(kind="text", ref="artifact:artifact-1:text", fingerprint=_SHA, **extra):
    value = {"kind": kind, "ref": ref, "fingerprint": fingerprint}
    value.update(extra)
    return value


class NormalizeTests(unittest.TestCase):
    def test_valid_reference_is_normalized_and_note_trimmed(self):
        out = acceptance_evidence_refs.normalize([_ref(note="  定位用  ")], 0)
        self.assertEqual(out, [{"kind": "text", "ref": "artifact:artifact-1:text",
                                "fingerprint": _SHA, "note": "定位用"}])

    def test_commit_fingerprint_allows_git_sha256(self):
        acceptance_evidence_refs.normalize(
            [_ref(kind="commit", ref="artifact:artifact-1:commit", fingerprint="c" * 40)], 0)

    def test_unknown_field_is_rejected(self):
        with self.assertRaises(HTTPException) as caught:
            acceptance_evidence_refs.normalize([_ref(url="https://x")], 0)
        self.assertEqual(caught.exception.detail["parameters"]["reason"], "invalid_shape")
        self.assertEqual(caught.exception.detail["parameters"]["path"],
                         ["report", "checks", 0, "evidenceRefs", 0])

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(HTTPException) as caught:
            acceptance_evidence_refs.normalize([_ref(kind="secret")], 1)
        self.assertEqual(caught.exception.detail["parameters"]["reason"], "invalid_kind")

    def test_malformed_fingerprint_is_rejected(self):
        for bad in ("short", _SHA.upper(), "g" * 64):
            with self.assertRaises(HTTPException) as caught:
                acceptance_evidence_refs.normalize([_ref(fingerprint=bad)], 2)
            self.assertEqual(caught.exception.detail["parameters"]["reason"], "invalid_fingerprint")

    def test_duplicate_reference_is_rejected(self):
        with self.assertRaises(HTTPException) as caught:
            acceptance_evidence_refs.normalize([_ref(), _ref()], 3)
        self.assertEqual(caught.exception.detail["parameters"]["reason"], "duplicate_ref")

    def test_oversized_list_is_rejected_without_index(self):
        with self.assertRaises(HTTPException) as caught:
            acceptance_evidence_refs.normalize([_ref()] * 21, 4)
        self.assertEqual(caught.exception.detail["parameters"]["path"],
                         ["report", "checks", 4, "evidenceRefs"])


class OptionsTests(unittest.TestCase):
    def artifact(self, **manifest):
        base = {"schemaVersion": "soduwork.delivery/1", "complete": True,
                "primary": [], "problems": [], "text": "一篇待审阅的作文"}
        base.update(manifest)
        return am.ArtifactVersion(id="artifact-1", task_id="review-task", seq=1,
                                  kind="output", checksum=_SHA, state="candidate", manifest=base)

    def gate_evidence(self, **extra):
        row = {"id": "artifact:artifact-1:text", "kind": "text",
               "source": {"artifactVersionId": "artifact-1"}}
        row.update(extra)
        return [row]

    def test_fixed_artifact_text_evidence_is_offered(self):
        out = acceptance_evidence_refs.options(self.artifact(), self.gate_evidence())
        self.assertEqual(out, [{"kind": "text", "ref": "artifact:artifact-1:text",
                                "fingerprint": _SHA}])

    def test_cross_task_evidence_is_never_offered(self):
        out = acceptance_evidence_refs.options(self.artifact(), self.gate_evidence(
            source={"artifactVersionId": "artifact-9"}))
        self.assertEqual(out, [])

    def test_legacy_attachment_without_digest_is_not_invented(self):
        out = acceptance_evidence_refs.options(self.artifact(), self.gate_evidence(
            id="att-1", kind="file", attachmentId="att-1"))
        self.assertEqual(out, [])

    def test_attachment_with_matching_frozen_digest_is_offered(self):
        artifact = self.artifact(files=[{"id": "att-1", "sha256": _SHA, "size": 3}])
        out = acceptance_evidence_refs.options(artifact, self.gate_evidence(
            id="att-1", kind="file", attachmentId="att-1", meta={"sha256": _SHA}, size=3))
        self.assertEqual(out, [{"kind": "file", "ref": "att-1", "fingerprint": _SHA}])

    def test_attachment_with_changed_digest_is_not_offered(self):
        artifact = self.artifact(files=[{"id": "att-1", "sha256": _SHA, "size": 3}])
        out = acceptance_evidence_refs.options(artifact, self.gate_evidence(
            id="att-1", kind="file", attachmentId="att-1", meta={"sha256": _OTHER_SHA}, size=3))
        self.assertEqual(out, [])


class VerifyTests(unittest.TestCase):
    def test_matching_references_pass(self):
        choices = [{"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": _SHA}]
        report = {"checks": [{"evidenceRefs": [{"kind": "text", "ref": "artifact:artifact-1:text",
                                                "fingerprint": _SHA}]}]}
        acceptance_evidence_refs.verify(report, choices)

    def test_changed_fingerprint_fails_as_unbound_or_changed(self):
        choices = [{"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": _SHA}]
        report = {"checks": [{"evidenceRefs": [{"kind": "text", "ref": "artifact:artifact-1:text",
                                                "fingerprint": _OTHER_SHA}]}]}
        with self.assertRaises(HTTPException) as caught:
            acceptance_evidence_refs.verify(report, choices)
        self.assertEqual(caught.exception.detail["parameters"]["reason"], "unbound_or_changed")


class AcceptanceEvidenceRefFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        memory_name = "soduwork_evidence_refs_" + uuid.uuid4().hex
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
            kind="output", checksum=_SHA, state="candidate",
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
        self.publish.start()
        self.addCleanup(self.publish.stop)
        self.notify.start()
        self.addCleanup(self.notify.stop)

    def body(self, refs=None, omit=False):
        checks = [
            {"criterion": "criterion-1", "result": "pass", "evidence": "正文第 1 段围绕主题展开"},
            {"criterion": "criterion-2", "result": "pass", "evidence": "统计正文汉字得到 410 字"},
        ]
        if not omit:
            for check in checks:
                if refs is not None:
                    check["evidenceRefs"] = refs
        return {"approvalId": "approval-1", "artifactVersionId": "artifact-1",
                "requirementVersion": 1,
                "report": {"verdict": "approve", "summary": "已逐项复核作文", "checks": checks}}

    async def test_context_offers_only_fingerprinted_fixed_evidence(self):
        value = await api.task_acceptance_context(self.task.id, self.client, self.session)
        self.assertEqual(value["evidenceRefOptions"],
                         [{"kind": "text", "ref": "artifact:artifact-1:text", "fingerprint": _SHA}])

    async def test_valid_reference_approves_and_is_frozen_in_report(self):
        result = await api.auto_review_task_artifact(
            self.task.id, self.body([_ref()]), self.client, self.session)
        self.assertEqual(result["verdict"], "approved")
        saved = self.request.context["aiAcceptanceReports"]["reviewer"]["report"]
        self.assertEqual(saved["checks"][0]["evidenceRefs"],
                         [{"kind": "text", "ref": "artifact:artifact-1:text",
                           "fingerprint": _SHA}])

    async def test_changed_fingerprint_fails_before_any_decision(self):
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(
                self.task.id, self.body([_ref(fingerprint=_OTHER_SHA)]), self.client, self.session)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(caught.exception.detail["parameters"]["reason"], "unbound_or_changed")
        self.assertEqual(self.request.status, "pending")
        self.assertIsNone(self.task.reviewed_at)

    async def test_cross_task_reference_fails_before_any_decision(self):
        with self.assertRaises(HTTPException) as caught:
            await api.auto_review_task_artifact(
                self.task.id, self.body([_ref(ref="artifact:artifact-9:text")]),
                self.client, self.session)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(self.request.status, "pending")
        self.assertIsNone(self.task.reviewed_at)

    async def test_omitted_refs_and_empty_array_are_equivalent_on_retry(self):
        first = self.body(omit=True)
        await api.auto_review_task_artifact(self.task.id, first, self.client, self.session)
        self.assertEqual(self.request.status, "approved")
        # A committed retry with an empty array must not conflict with the omitted field.
        retry = self.body([_ref()])
        retry["report"]["summary"] = first["report"]["summary"]
        result = await api.auto_review_task_artifact(self.task.id, retry, self.client, self.session)
        self.assertTrue(result.get("already"))


class CanonicalReportTests(unittest.TestCase):
    def test_empty_array_and_omitted_field_compare_equal(self):
        saved = {"verdict": "approve", "summary": "s", "checks": [
            {"criterion": "criterion-1", "result": "pass", "evidence": "e"}]}
        incoming = {"verdict": "approve", "summary": "s", "checks": [
            {"criterion": "criterion-1", "result": "pass", "evidence": "e", "evidenceRefs": []}]}
        self.assertTrue(task_acceptance_review._same_report(saved, incoming))
        self.assertTrue(task_acceptance_review._same_report(incoming, saved))

    def test_actual_reference_change_still_conflicts(self):
        saved = {"verdict": "approve", "summary": "s", "checks": [
            {"criterion": "criterion-1", "result": "pass", "evidence": "e",
             "evidenceRefs": [{"kind": "text", "ref": "r", "fingerprint": _SHA}]}]}
        incoming = {"verdict": "approve", "summary": "s", "checks": [
            {"criterion": "criterion-1", "result": "pass", "evidence": "e",
             "evidenceRefs": [{"kind": "text", "ref": "r", "fingerprint": _OTHER_SHA}]}]}
        self.assertFalse(task_acceptance_review._same_report(saved, incoming))


if __name__ == "__main__":
    unittest.main()
