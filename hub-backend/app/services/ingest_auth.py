"""Ingest token authentication for integrations.

Tokens are stored as SHA-256 digests; the plaintext exists only in the create/rotate
response. Legacy rows that still carry a plaintext token are verified with a constant-time
comparison and upgraded to hashed storage on first successful use, so a database leak no
longer exposes live integration credentials for any token that has been used since upgrade.
"""
from __future__ import annotations

import hashlib
import hmac

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Integration


def ingest_token_digest(token: str) -> str:
    """Return the SHA-256 hex digest of an ingest token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def integration_by_ingest_token(session: AsyncSession, token: str | None) -> Integration | None:
    """Resolve an integration by its ingest token, or None when the token does not match.

    Hash lookup runs first. Legacy plaintext rows fall back to an indexed exact-match query
    confirmed with hmac.compare_digest, then upgrade in place to hashed storage.
    """
    if not token:
        return None
    digest = ingest_token_digest(token)
    res = await session.execute(select(Integration).where(Integration.ingest_token_hash == digest))
    integ = res.scalar_one_or_none()
    if integ is not None:
        return integ
    res = await session.execute(select(Integration).where(Integration.ingest_token == token))
    legacy = res.scalar_one_or_none()
    if legacy is None or not hmac.compare_digest(str(legacy.ingest_token or ""), token):
        return None
    legacy.ingest_token_hash = digest
    legacy.ingest_token = None
    await session.commit()
    await session.refresh(legacy)
    return legacy
