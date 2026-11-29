"""Ingest tokens are stored hashed; plaintext exists only in the create/rotate response.

Legacy plaintext rows keep authenticating and upgrade to hashed storage on first use, so a
database leak no longer exposes live integration credentials after upgrade.
"""
import sqlite3
import unittest
import uuid
from contextlib import closing

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models
from app.services.aggregation import create_integration, rotate_integration_token
from app.services.ingest_auth import ingest_token_digest, integration_by_ingest_token
from test_unified_requirements import _schema_template


class IngestTokenHashTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        memory_name = "soduwork_ingest_token_" + uuid.uuid4().hex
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

    async def test_create_stores_hash_only_and_reveals_once(self):
        result = await create_integration(self.session, "ci-bridge")
        token = result["ingestToken"]
        self.assertTrue(token.startswith("ingest_"))
        row = (await self.session.execute(
            select(models.Integration).where(models.Integration.name == "ci-bridge")
        )).scalar_one()
        self.assertIsNone(row.ingest_token)
        self.assertEqual(row.ingest_token_hash, ingest_token_digest(token))
        self.assertTrue(result["ingestTokenSet"])

    async def test_hashed_token_authenticates(self):
        result = await create_integration(self.session, "ci-bridge")
        token = result["ingestToken"]
        integ = await integration_by_ingest_token(self.session, token)
        self.assertIsNotNone(integ)
        self.assertEqual(integ.name, "ci-bridge")
        self.assertIsNone(await integration_by_ingest_token(self.session, token + "x"))
        self.assertIsNone(await integration_by_ingest_token(self.session, None))

    async def test_legacy_plaintext_row_upgrades_on_first_use(self):
        legacy_token = "ingest_legacyplaintext01"
        self.session.add(models.Integration(
            id="legacy-integ", name="legacy", type="generic",
            ingest_token=legacy_token, ingest_token_hash=None,
        ))
        await self.session.commit()
        integ = await integration_by_ingest_token(self.session, legacy_token)
        self.assertIsNotNone(integ)
        self.assertEqual(integ.id, "legacy-integ")
        self.assertIsNone(integ.ingest_token)
        self.assertEqual(integ.ingest_token_hash, ingest_token_digest(legacy_token))
        # The upgraded row keeps authenticating through the hash path.
        again = await integration_by_ingest_token(self.session, legacy_token)
        self.assertIsNotNone(again)

    async def test_rotate_replaces_hash_and_revokes_old_token(self):
        created = await create_integration(self.session, "ci-bridge")
        old_token = created["ingestToken"]
        rotated = await rotate_integration_token(self.session, created["id"])
        new_token = rotated["ingestToken"]
        self.assertNotEqual(old_token, new_token)
        self.assertIsNone(await integration_by_ingest_token(self.session, old_token))
        self.assertIsNotNone(await integration_by_ingest_token(self.session, new_token))


if __name__ == "__main__":
    unittest.main()
