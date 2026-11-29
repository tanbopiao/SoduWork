"""Commit-boundary tests for the approval revocation path.

The revocation, its executor-stop records and the rework reschedule must share one
transaction: a mid-path commit (previously inside _stop_executors) could persist a
revoked request without the rework that must follow it. Composed callers hold the
commit via commit=False and commit once the whole unit is in place.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models, automation_models as am
from app.db import Base
from app.services import ai_exec, release_control, workflow_control


def _stub_stop(*_args, **_kwargs):
    async def _load(_session, force=False):
        return {"name": "local", "cfg": {}}

    def _stop(_ctx, _ref):
        return {"ok": True}

    return _load, _stop


class RevokeCommitBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='revoke-boundary-test-')
        self.engine = create_async_engine('sqlite+aiosqlite:///' + (Path(self.directory.name) / 'test.db').as_posix())
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql('PRAGMA journal_mode=WAL')
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions() as session:
            session.add_all([models.User(id='reviewer', username='reviewer', is_active=True),
                models.Client(id='device', user_ref='reviewer', auth_state='active'),
                models.Task(id='task', title='Boundary', kind='requirement', status='doing',
                    created_by='reviewer', owner_client_id='device', owner_user_id='reviewer',
                    acceptance_criteria=['Correct file'])])
            await session.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.directory.cleanup()

    async def _approved_review(self, session):
        """A code artifact with one approved review request assigned to the creator."""
        reviewer = await session.get(models.User, 'reviewer')
        artifact = am.ArtifactVersion(task_id='task', kind='code', state='reviewed',
            checksum='sha256:boundary', manifest={'complete': True, 'files': [], 'text': 'ok'},
            created_by_kind='user', created_by_id='reviewer')
        session.add(artifact)
        await session.flush()
        request = am.ApprovalRequest(task_id='task', artifact_version_id=artifact.id,
            action='review', status='approved', created_by='reviewer')
        session.add(request)
        await session.flush()
        session.add(am.ApprovalAssignment(request_id=request.id, user_id='reviewer',
            user_name='reviewer'))
        await session.commit()
        return artifact, request, reviewer

    async def _workflow_run(self, session):
        run = am.WorkflowRun(task_id='task', plugin_id='plugin', plugin_version_id='pv',
            state='running', input={}, output={}, context={}, initiated_by='reviewer')
        session.add(run)
        await session.commit()
        return run

    async def test_stop_executors_deferred_commit_stays_in_caller_transaction(self):
        run = None
        async with self.sessions() as session:
            run = await self._workflow_run(session)
            with patch.object(ai_exec, 'load', new=_stub_stop()[0]), \
                    patch.object(ai_exec, 'stop_sync', new=_stub_stop()[1]):
                stopped = await workflow_control._stop_executors(session, run,
                    [{'ref': 'turn-1', 'runnerId': '', 'provider': 'local'}], commit=False)
            self.assertEqual(len(stopped), 1)
            self.assertTrue(stopped[0]['ok'])
        # A second session must not see the uncommitted stop record yet.
        async with self.sessions() as other:
            fresh = await other.get(am.WorkflowRun, run.id)
            self.assertIsNone((fresh.output or {}).get('cancellation'))
        async with self.sessions() as session:
            fresh = await session.get(am.WorkflowRun, run.id)
            fresh.output = {**(fresh.output or {}), 'cancellation': {'stoppedExecutors': ['kept']}}
            await session.commit()
        async with self.sessions() as other:
            fresh = await other.get(am.WorkflowRun, run.id)
            self.assertEqual((fresh.output or {}).get('cancellation'), {'stoppedExecutors': ['kept']})

    async def test_stop_executors_default_commits_immediately(self):
        run = None
        async with self.sessions() as session:
            run = await self._workflow_run(session)
            with patch.object(ai_exec, 'load', new=_stub_stop()[0]), \
                    patch.object(ai_exec, 'stop_sync', new=_stub_stop()[1]):
                await workflow_control._stop_executors(session, run,
                    [{'ref': 'turn-1', 'runnerId': '', 'provider': 'local'}])
        async with self.sessions() as other:
            fresh = await other.get(am.WorkflowRun, run.id)
            self.assertEqual((fresh.output or {}).get('cancellation', {}).get('stoppedExecutors'),
                             [{'ref': 'turn-1', 'runnerId': '', 'provider': 'local',
                               'ok': True, 'error': ''}])

    async def test_revocation_with_deferred_commit_is_invisible_until_outer_commit(self):
        async with self.sessions() as session:
            task = await session.get(models.Task, 'task')
            artifact, request, reviewer = await self._approved_review(session)
            out = await release_control.revoke_approval(session, task, reviewer,
                request.id, note='边界验证', commit=False)
            self.assertTrue(out['ok'])
        # The revocation is pending in the caller's transaction, not persisted.
        async with self.sessions() as other:
            fresh = await other.get(am.ApprovalRequest, request.id)
            self.assertEqual(fresh.status, 'approved')
            version = await other.get(am.ArtifactVersion, artifact.id)
            self.assertEqual(version.state, 'reviewed')
        async with self.sessions() as session:
            task = await session.get(models.Task, 'task')
            reviewer = await session.get(models.User, 'reviewer')
            fresh = await session.get(am.ApprovalRequest, request.id)
            fresh.status = 'approved'
            await session.commit()
            out = await release_control.revoke_approval(session, task, reviewer,
                request.id, note='边界验证', commit=False)
            self.assertTrue(out['ok'])
            await session.commit()
        async with self.sessions() as other:
            fresh = await other.get(am.ApprovalRequest, request.id)
            self.assertEqual(fresh.status, 'revoked')
            version = await other.get(am.ArtifactVersion, artifact.id)
            self.assertEqual(version.state, 'candidate')

    async def test_revocation_default_commits_atomically(self):
        async with self.sessions() as session:
            task = await session.get(models.Task, 'task')
            _artifact, request, reviewer = await self._approved_review(session)
            out = await release_control.revoke_approval(session, task, reviewer,
                request.id, note='默认提交')
            self.assertTrue(out['ok'])
        async with self.sessions() as other:
            fresh = await other.get(am.ApprovalRequest, request.id)
            self.assertEqual(fresh.status, 'revoked')
            events = list((await other.scalars(select(models.TaskEvent).where(
                models.TaskEvent.task_id == 'task'))).all())
            self.assertTrue(any(e.kind == 'release.revoked' for e in events))


if __name__ == '__main__':
    unittest.main()
