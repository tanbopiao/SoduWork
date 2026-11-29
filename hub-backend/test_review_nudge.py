"""Stalled acceptance reviews get a throttled stakeholder nudge.

requirement_review_access has no staleness logic, so delivered work could sit
unreviewed forever. The sweep flags pending review requests past the threshold on
done-but-unreviewed tasks, and sends at most one notice per task per interval.
"""
import sqlite3
import unittest
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import automation_models as am
from app import models
from app.services import review_nudge
from test_unified_requirements import _schema_template

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _stale(seconds: int = review_nudge.STALE_SECONDS) -> datetime:
    return NOW - timedelta(seconds=seconds + 3600)


class ReviewNudgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        review_nudge.reset_for_test()
        memory_name = "soduwork_review_nudge_" + uuid.uuid4().hex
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
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)
        self.session = self.sessionmaker()
        self.addAsyncCleanup(self.session.close)
        # nudge_once opens its own sessions; point it at the test database.
        patcher = patch("app.services.review_nudge.SessionLocal", self.sessionmaker)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _task(self, **overrides):
        fields = dict(id="t1", title="写作文", status="done", reviewed_at=None,
                      archived_at=None)
        fields.update(overrides)
        task = models.Task(**fields)
        self.session.add(task)
        return task

    def _request(self, task_id="t1", **overrides):
        fields = dict(id="r1", task_id=task_id, artifact_version_id="v1",
                      action="review", status="pending", created_at=_stale())
        fields.update(overrides)
        request = am.ApprovalRequest(**fields)
        self.session.add(request)
        return request

    async def _pairs(self):
        return await review_nudge.stalled_reviews(self.session, now=NOW)

    async def test_stale_pending_review_is_detected(self):
        self._task()
        self._request()
        await self.session.commit()
        pairs = await self._pairs()
        self.assertEqual([t.id for _, t in pairs], ["t1"])

    async def test_fresh_request_is_not_stalled(self):
        self._task()
        self._request(created_at=NOW - timedelta(hours=1))
        await self.session.commit()
        self.assertEqual(await self._pairs(), [])

    async def test_reviewed_task_is_skipped(self):
        self._task(reviewed_at=NOW)
        self._request()
        await self.session.commit()
        self.assertEqual(await self._pairs(), [])

    async def test_not_done_task_is_skipped(self):
        self._task(status="doing")
        self._request()
        await self.session.commit()
        self.assertEqual(await self._pairs(), [])

    async def test_archived_task_is_skipped(self):
        self._task(archived_at=NOW)
        self._request()
        await self.session.commit()
        self.assertEqual(await self._pairs(), [])

    async def test_non_review_action_and_resolved_request_are_skipped(self):
        self._task()
        self._request(id="r2", action="merge")
        self._request(id="r3", status="approved")
        await self.session.commit()
        self.assertEqual(await self._pairs(), [])

    async def test_duplicate_requests_collapse_to_oldest(self):
        self._task()
        # Same-version duplicate gates are structurally blocked since migration
        # 0101; several live gates on one task (different versions or streams)
        # still collapse to one notice, oldest first.
        self._request(id="old", created_at=_stale(seconds=3 * review_nudge.STALE_SECONDS))
        self._request(id="new", artifact_version_id="v2", created_at=_stale())
        await self.session.commit()
        pairs = await self._pairs()
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][0].id, "old")

    async def test_nudge_once_notifies_each_stalled_task_once(self):
        self._task(id="t1", title="写作文")
        self._request(task_id="t1")
        self._task(id="t2", title="做网站")
        self._request(id="r2", task_id="t2", artifact_version_id="v2")
        await self.session.commit()
        with patch("app.services.notify.notify_task", return_value=1) as sender:
            counts = await review_nudge.nudge_once(now=NOW)
        self.assertEqual(counts["notified"], 2)
        self.assertEqual(sender.call_count, 2)
        texts = [call.args[2] for call in sender.call_args_list]
        self.assertTrue(any("写作文" in text for text in texts))

    async def test_notice_is_throttled_per_task(self):
        self._task()
        self._request()
        await self.session.commit()
        with patch("app.services.notify.notify_task", return_value=1) as sender:
            first = await review_nudge.nudge_once(now=NOW)
            second = await review_nudge.nudge_once(now=NOW + timedelta(hours=1))
        self.assertEqual(first["notified"], 1)
        self.assertEqual(second["notified"], 0)
        self.assertEqual(second["throttled"], 1)
        self.assertEqual(sender.call_count, 1)

    def test_message_mentions_title_and_hours(self):
        text = review_nudge.stalled_message("写作文", 25.4)
        self.assertIn("写作文", text)
        self.assertIn("25", text)
        self.assertIn("验收", text)


if __name__ == "__main__":
    unittest.main()
