"""Unified tenant-scope gates in services.rbac.

Org-scoped resources and managed users previously re-implemented the same subtree
check inline across API modules, with two subtly different policies (an unscoped
resource is global; an unbound user is company-level and out of reach). The gates
now live in one place; these tests pin both policies.
"""
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models
from app.db import Base
from app.services import rbac


class OrgScopeGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='org-scope-gate-test-')
        self.engine = create_async_engine('sqlite+aiosqlite:///' + (Path(self.directory.name) / 'test.db').as_posix())
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions() as session:
            session.add_all([
                models.OrgUnit(id='org-root', name='Root'),
                models.OrgUnit(id='org-child', name='Child', parent_id='org-root'),
                models.OrgUnit(id='org-other', name='Other'),
                models.User(id='super', username='super', is_active=True, is_super=True),
                models.User(id='admin', username='admin', is_active=True, org_id='org-root'),
                models.User(id='unbound', username='unbound', is_active=True),
                models.User(id='member', username='member', is_active=True, org_id='org-child'),
                models.User(id='outsider', username='outsider', is_active=True, org_id='org-other'),
            ])
            await session.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.directory.cleanup()

    async def _users(self):
        async with self.sessions() as session:
            return {u.id: u for u in (await session.scalars(select(models.User))).all()}

    async def test_resource_gate_global_resource_passes_for_everyone(self):
        users = await self._users()
        async with self.sessions() as session:
            # An unscoped resource carries no org boundary and passes for org admins.
            await rbac.assert_org_in_scope(session, users['admin'], None)
            await rbac.assert_org_in_scope(session, users['admin'], '')

    async def test_resource_gate_super_passes_and_out_of_scope_denied(self):
        users = await self._users()
        async with self.sessions() as session:
            await rbac.assert_org_in_scope(session, users['super'], 'org-other')
            with self.assertRaises(HTTPException) as caught:
                await rbac.assert_org_in_scope(session, users['admin'], 'org-other')
            self.assertEqual(caught.exception.status_code, 403)
            self.assertEqual(caught.exception.detail, '只能在自己管辖的部门内操作')
            # The management subtree includes descendants.
            await rbac.assert_org_in_scope(session, users['admin'], 'org-child')

    async def test_resource_gate_unbound_admin_sees_no_scoped_resource(self):
        users = await self._users()
        async with self.sessions() as session:
            with self.assertRaises(HTTPException):
                await rbac.assert_org_in_scope(session, users['unbound'], 'org-root')

    async def test_user_gate_denies_unbound_target_for_org_admin(self):
        users = await self._users()
        async with self.sessions() as session:
            # An unbound account is company-level: even an in-scope admin cannot manage it.
            with self.assertRaises(HTTPException) as caught:
                await rbac.assert_user_in_scope(session, users['admin'], users['unbound'])
            self.assertEqual(caught.exception.status_code, 403)
            # Custom detail messages survive the unified gate.
            with self.assertRaises(HTTPException) as caught:
                await rbac.assert_user_in_scope(session, users['admin'], users['outsider'],
                                                detail='只能管理自己管辖部门的额度')
            self.assertEqual(caught.exception.detail, '只能管理自己管辖部门的额度')
            await rbac.assert_user_in_scope(session, users['admin'], users['member'])
            await rbac.assert_user_in_scope(session, users['super'], users['outsider'])


if __name__ == '__main__':
    unittest.main()
